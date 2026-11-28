#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <limits.h>
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

/* 3-phase 12-tap Kaiser-sinc 4x oversampling FIR (phases 0.25, 0.50, 0.75; phase 0 is sample tap 5). */
static const double TP_FIR[3][12] = {
    {-0.0048795552, 0.0147195553, -0.0343008319, 0.0724019567, -0.1634470955, 0.8977754542,
      0.2900836869, -0.1060842763, 0.0500492785, -0.0229328136, 0.0088858059, -0.0022711647},
    {-0.0048438699, 0.0163294870, -0.0398362734, 0.0851504696, -0.1844453255, 0.6276455123,
      0.6276455123, -0.1844453255, 0.0851504696, -0.0398362734, 0.0163294870, -0.0048438699},
    {-0.0022711647, 0.0088858059, -0.0229328136, 0.0500492785, -0.1060842763, 0.2900836869,
      0.8977754542, -0.1634470955, 0.0724019567, -0.0343008319, 0.0147195553, -0.0048795552}
};

/* Fixed-size accumulators, immutable input, no Live API access. */
static int read_state(PyObject *obj, double *out, int count) {
    PyObject *seq = PySequence_Fast(obj, "Accumulator must be a sequence");
    if (!seq) return 0;
    if (PySequence_Fast_GET_SIZE(seq) != count) {
        Py_DECREF(seq);
        PyErr_SetString(PyExc_ValueError, "Accumulator length mismatch");
        return 0;
    }
    for (int i = 0; i < count; i++) {
        out[i] = PyFloat_AsDouble(PySequence_Fast_GET_ITEM(seq, i));
        if (PyErr_Occurred()) { Py_DECREF(seq); return 0; }
    }
    Py_DECREF(seq);
    return 1;
}

static PyObject *pcm_accumulate(PyObject *self, PyObject *args) {
    PyObject *bytes, *states[4];
    int width, channels;
    double a[4][8];
    if (!PyArg_ParseTuple(args, "OiiOOOO", &bytes, &width, &channels,
                          &states[0], &states[1], &states[2], &states[3])) return NULL;
    if (!PyBytes_Check(bytes) || width < 1 || width > 4 || channels < 1 || channels > 8) {
        PyErr_SetString(PyExc_ValueError, "Expected PCM bytes, width 1-4, channels 1-8");
        return NULL;
    }
    Py_ssize_t size = PyBytes_GET_SIZE(bytes);
    if (size % (width * channels)) {
        PyErr_SetString(PyExc_ValueError, "Incomplete PCM frame");
        return NULL;
    }
    for (int j = 0; j < 4; j++) if (!read_state(states[j], a[j], channels)) return NULL;
    const unsigned char *data = (const unsigned char *)PyBytes_AS_STRING(bytes);
    int64_t scale = (int64_t)1 << (8 * width - 1);
    Py_BEGIN_ALLOW_THREADS
    for (Py_ssize_t offset = 0, sample = 0; offset < size; offset += width, sample++) {
        int channel = (int)(sample % channels);
        uint32_t raw = 0;
        for (int b = 0; b < width; b++) raw |= (uint32_t)data[offset + b] << (8 * b);
        int64_t integer = width == 1 ? (int64_t)raw - 128 :
            ((raw & (uint32_t)scale) ? (int64_t)raw - 2 * scale : (int64_t)raw);
        double value = (double)integer / (double)scale;
        double absolute = fabs(value);
        if (absolute > a[0][channel]) a[0][channel] = absolute;
        a[1][channel] += value * value;
        a[2][channel] += value;
        a[3][channel] += (integer <= -scale || integer >= scale - 1);
    }
    Py_END_ALLOW_THREADS
    PyObject *result = PyTuple_New(4);
    if (!result) return NULL;
    for (int j = 0; j < 4; j++) {
        PyObject *list = PyList_New(channels);
        if (!list) { Py_DECREF(result); return NULL; }
        for (int c = 0; c < channels; c++) {
            PyObject *value = PyFloat_FromDouble(a[j][c]);
            if (!value) { Py_DECREF(list); Py_DECREF(result); return NULL; }
            PyList_SET_ITEM(list, c, value);
        }
        PyTuple_SET_ITEM(result, j, list);
    }
    return result;
}

static void compensated_add(double value, double *sum, double *correction) {
    double total = *sum + value;
    *correction += fabs(*sum) >= fabs(value) ? (*sum - total) + value : (value - total) + *sum;
    *sum = total;
}

static PyObject *float_stats(PyObject *self, PyObject *args) {
    PyObject *bytes;
    Py_ssize_t count;
    if (!PyArg_ParseTuple(args, "On", &bytes, &count)) return NULL;
    if (!PyBytes_Check(bytes) || count < 0 || count > PyBytes_GET_SIZE(bytes) / 8) {
        PyErr_SetString(PyExc_ValueError, "Expected native-endian float64 bytes and a valid count");
        return NULL;
    }
    const char *data = PyBytes_AS_STRING(bytes);
    double peak = 0, sum = 0, square = 0, sum_error = 0, square_error = 0;
    Py_ssize_t full_scale = 0;
    int invalid = 0;
    Py_BEGIN_ALLOW_THREADS
    for (Py_ssize_t i = 0; i < count; i++) {
        double value;
        memcpy(&value, data + i * 8, 8);
        double squared = value * value;
        if (!isfinite(value) || !isfinite(squared)) { invalid = 1; break; }
        double absolute = fabs(value);
        if (absolute > peak) peak = absolute;
        full_scale += absolute >= 1.0;
        compensated_add(value, &sum, &sum_error);
        compensated_add(squared, &square, &square_error);
    }
    Py_END_ALLOW_THREADS
    if (invalid || !isfinite(sum + sum_error) || !isfinite(square + square_error)) {
        PyErr_SetString(PyExc_ValueError, "Audio contains NaN or infinite samples, or overflowing energy");
        return NULL;
    }
    return Py_BuildValue("dddn", peak, square + square_error, sum + sum_error, full_scale);
}

/* Unpack interleaved little-endian integer PCM bytes into per-channel float64 plane bytes. */
static PyObject *pcm_to_planes(PyObject *self, PyObject *args) {
    PyObject *bytes;
    int width, channels;
    if (!PyArg_ParseTuple(args, "Oii", &bytes, &width, &channels)) return NULL;
    if (!PyBytes_Check(bytes) || width < 1 || width > 4 || channels < 1 || channels > 8) {
        PyErr_SetString(PyExc_ValueError, "Expected PCM bytes, width 1-4, channels 1-8");
        return NULL;
    }
    Py_ssize_t size = PyBytes_GET_SIZE(bytes);
    Py_ssize_t frame_bytes = (Py_ssize_t)width * channels;
    if (size % frame_bytes) {
        PyErr_SetString(PyExc_ValueError, "Incomplete PCM frame");
        return NULL;
    }
    Py_ssize_t frames = size / frame_bytes;
    if (frames > PY_SSIZE_T_MAX / (Py_ssize_t)sizeof(double)) {
        PyErr_SetString(PyExc_OverflowError, "PCM frame count exceeds buffer size limits");
        return NULL;
    }
    PyObject *tuple = PyTuple_New(channels);
    if (!tuple) return NULL;
    double *out[8] = {NULL};
    for (int c = 0; c < channels; c++) {
        PyObject *buf = PyBytes_FromStringAndSize(NULL, frames * (Py_ssize_t)sizeof(double));
        if (!buf) { Py_DECREF(tuple); return NULL; }
        out[c] = (double *)PyBytes_AS_STRING(buf);
        PyTuple_SET_ITEM(tuple, c, buf);
    }
    const unsigned char *data = (const unsigned char *)PyBytes_AS_STRING(bytes);
    int64_t scale = (int64_t)1 << (8 * width - 1);
    double inv_scale = 1.0 / (double)scale;
    Py_BEGIN_ALLOW_THREADS
    for (Py_ssize_t f = 0, off = 0; f < frames; f++) {
        for (int c = 0; c < channels; c++, off += width) {
            uint32_t raw = 0;
            for (int b = 0; b < width; b++) raw |= (uint32_t)data[off + b] << (8 * b);
            int64_t integer = width == 1 ? (int64_t)raw - 128 :
                ((raw & (uint32_t)scale) ? (int64_t)raw - 2 * scale : (int64_t)raw);
            out[c][f] = (double)integer * inv_scale;
        }
    }
    Py_END_ALLOW_THREADS
    return tuple;
}

/* Process one float64 plane through 2 cascaded biquads (K-weighting) + 4x Kaiser-sinc true peak.
 * Args: bytes, count, coeffs (10 doubles: b1_0..2, a1_1..2, b2_0..2, a2_1..2),
 *       state (15 doubles: z1_1, z1_2, z2_1, z2_2, hist[0..10]), apply_k (int).
 * Returns: (k_energy_sum, true_peak, new_state_tuple_of_15).
 */
static PyObject *analyze_channel_dsp(PyObject *self, PyObject *args) {
    PyObject *bytes, *coeffs_obj, *state_obj;
    Py_ssize_t count;
    int apply_k;
    double c[10], s[15];
    if (!PyArg_ParseTuple(args, "OnOOi", &bytes, &count, &coeffs_obj, &state_obj, &apply_k))
        return NULL;
    if (!PyBytes_Check(bytes) || count < 0 || count > PyBytes_GET_SIZE(bytes) / 8) {
        PyErr_SetString(PyExc_ValueError, "Expected native-endian float64 bytes and valid count");
        return NULL;
    }
    if (!read_state(coeffs_obj, c, 10) || !read_state(state_obj, s, 15)) return NULL;
    const char *data = PyBytes_AS_STRING(bytes);
    double z1_1 = s[0], z1_2 = s[1], z2_1 = s[2], z2_2 = s[3];
    double win[12];
    for (int k = 0; k < 11; k++) win[k] = s[4 + k];
    double b10 = c[0], b11 = c[1], b12 = c[2], a11 = c[3], a12 = c[4];
    double b20 = c[5], b21 = c[6], b22 = c[7], a21 = c[8], a22 = c[9];
    double k_sum = 0.0, k_err = 0.0, tpeak = 0.0;
    int invalid = 0;
    Py_BEGIN_ALLOW_THREADS
    for (Py_ssize_t i = 0; i < count; i++) {
        double x;
        memcpy(&x, data + i * 8, 8);
        if (!isfinite(x)) { invalid = 1; break; }
        win[11] = x;
        double ax = fabs(x);
        if (ax > tpeak) tpeak = ax;
        double a5 = fabs(win[5]);
        if (a5 > tpeak) tpeak = a5;
        double max_w = 0.0;
        for (int k = 0; k < 12; k++) {
            double ak = fabs(win[k]);
            if (ak > max_w) max_w = ak;
        }
        /* Exact L1 norm of each FIR phase is < 1.95; skip convolution when peak cannot beat tpeak. */
        if (max_w * 1.95 > tpeak) {
            for (int p = 0; p < 3; p++) {
                double acc = 0.0;
                for (int k = 0; k < 12; k++) acc += TP_FIR[p][k] * win[k];
                double ap = fabs(acc);
                if (ap > tpeak) tpeak = ap;
            }
        }
        for (int k = 0; k < 11; k++) win[k] = win[k + 1];
        if (apply_k) {
            double u = b10 * x + z1_1;
            z1_1 = b11 * x - a11 * u + z1_2;
            z1_2 = b12 * x - a12 * u;
            double v = b20 * u + z2_1;
            z2_1 = b21 * u - a21 * v + z2_2;
            z2_2 = b22 * u - a22 * v;
            double v2 = v * v;
            if (!isfinite(v2)) { invalid = 1; break; }
            compensated_add(v2, &k_sum, &k_err);
        }
    }
    Py_END_ALLOW_THREADS
    if (invalid || !isfinite(k_sum + k_err) || !isfinite(tpeak)) {
        PyErr_SetString(PyExc_ValueError, "Audio contains NaN or infinite samples, or overflowing energy");
        return NULL;
    }
    PyObject *new_state = PyTuple_New(15);
    if (!new_state) return NULL;
    double out_s[15];
    out_s[0] = z1_1; out_s[1] = z1_2; out_s[2] = z2_1; out_s[3] = z2_2;
    for (int k = 0; k < 11; k++) out_s[4 + k] = win[k];
    for (int k = 0; k < 15; k++) {
        PyObject *val = PyFloat_FromDouble(out_s[k]);
        if (!val) { Py_DECREF(new_state); return NULL; }
        PyTuple_SET_ITEM(new_state, k, val);
    }
    PyObject *res = Py_BuildValue("ddO", k_sum + k_err, tpeak, new_state);
    Py_DECREF(new_state);
    return res;
}

/* Compute stereo cross-products for L and R float64 planes. */
static PyObject *stereo_stats(PyObject *self, PyObject *args) {
    PyObject *left_bytes, *right_bytes;
    Py_ssize_t count;
    if (!PyArg_ParseTuple(args, "OOn", &left_bytes, &right_bytes, &count)) return NULL;
    if (!PyBytes_Check(left_bytes) || !PyBytes_Check(right_bytes)
        || count < 0
        || count > PyBytes_GET_SIZE(left_bytes) / 8
        || count > PyBytes_GET_SIZE(right_bytes) / 8) {
        PyErr_SetString(PyExc_ValueError, "Expected two float64 plane buffers and valid count");
        return NULL;
    }
    const char *lp = PyBytes_AS_STRING(left_bytes);
    const char *rp = PyBytes_AS_STRING(right_bytes);
    double lr = 0.0, lr_e = 0.0, m2 = 0.0, m2_e = 0.0, s2 = 0.0, s2_e = 0.0;
    int invalid = 0;
    Py_BEGIN_ALLOW_THREADS
    for (Py_ssize_t i = 0; i < count; i++) {
        double l, r;
        memcpy(&l, lp + i * 8, 8);
        memcpy(&r, rp + i * 8, 8);
        double mid = 0.5 * (l + r);
        double side = 0.5 * (l - r);
        double lrp = l * r, mp = mid * mid, sp = side * side;
        if (!isfinite(lrp) || !isfinite(mp) || !isfinite(sp)) { invalid = 1; break; }
        compensated_add(lrp, &lr, &lr_e);
        compensated_add(mp, &m2, &m2_e);
        compensated_add(sp, &s2, &s2_e);
    }
    Py_END_ALLOW_THREADS
    if (invalid || !isfinite(lr + lr_e) || !isfinite(m2 + m2_e) || !isfinite(s2 + s2_e)) {
        PyErr_SetString(PyExc_ValueError, "Audio contains NaN or infinite samples, or overflowing energy");
        return NULL;
    }
    return Py_BuildValue("ddd", lr + lr_e, m2 + m2_e, s2 + s2_e);
}

/* Iterative radix-2 Cooley-Tukey FFT on real float64 frames of power-of-2 length N.
 * Returns one-sided Parseval-scaled Hann-windowed power spectrum (N/2 + 1 bins).
 */
static PyObject *spectrum_fft(PyObject *self, PyObject *args) {
    PyObject *mono_bytes;
    Py_ssize_t total_samples, nfft, hop;
    if (!PyArg_ParseTuple(args, "Onnn", &mono_bytes, &total_samples, &nfft, &hop)) return NULL;
    if (!PyBytes_Check(mono_bytes) || total_samples < 0
        || total_samples > PyBytes_GET_SIZE(mono_bytes) / 8
        || nfft < 64 || nfft > 8192 || (nfft & (nfft - 1)) != 0 || hop < 1) {
        PyErr_SetString(PyExc_ValueError, "Invalid audio buffer, power-of-2 nfft (64..8192), or hop");
        return NULL;
    }
    Py_ssize_t bins = nfft / 2 + 1;
    double *re = (double *)malloc((size_t)nfft * sizeof(double));
    double *im = (double *)malloc((size_t)nfft * sizeof(double));
    double *win = (double *)malloc((size_t)nfft * sizeof(double));
    double *acc = (double *)calloc((size_t)bins, sizeof(double));
    if (!re || !im || !win || !acc) {
        free(re); free(im); free(win); free(acc);
        return PyErr_NoMemory();
    }
    const char *src = PyBytes_AS_STRING(mono_bytes);
    Py_ssize_t frame_count = 0;
    int invalid = 0;
    Py_BEGIN_ALLOW_THREADS
    double win_power = 0.0;
    for (Py_ssize_t i = 0; i < nfft; i++) {
        win[i] = 0.5 * (1.0 - cos((2.0 * M_PI * (double)i) / (double)nfft));
        win_power += win[i] * win[i];
    }
    Py_ssize_t start = 0;
    for (;;) {
        for (Py_ssize_t i = 0; i < nfft; i++) {
            double v = 0.0;
            if (start + i < total_samples) memcpy(&v, src + (start + i) * 8, 8);
            if (!isfinite(v)) { invalid = 1; break; }
            re[i] = v * win[i];
            im[i] = 0.0;
        }
        if (invalid) break;
        /* Bit-reversal permutation */
        for (Py_ssize_t i = 1, j = 0; i < nfft; i++) {
            Py_ssize_t bit = nfft >> 1;
            for (; j & bit; bit >>= 1) j ^= bit;
            j ^= bit;
            if (i < j) {
                double tr = re[i]; re[i] = re[j]; re[j] = tr;
            }
        }
        /* Cooley-Tukey butterflies */
        for (Py_ssize_t len = 2; len <= nfft; len <<= 1) {
            double ang = -2.0 * M_PI / (double)len;
            double wlen_r = cos(ang), wlen_i = sin(ang);
            Py_ssize_t half = len >> 1;
            for (Py_ssize_t i = 0; i < nfft; i += len) {
                double wr = 1.0, wi = 0.0;
                for (Py_ssize_t j = 0; j < half; j++) {
                    Py_ssize_t u = i + j, v = u + half;
                    double tr = re[v] * wr - im[v] * wi;
                    double ti = re[v] * wi + im[v] * wr;
                    re[v] = re[u] - tr; im[v] = im[u] - ti;
                    re[u] += tr; im[u] += ti;
                    double nwr = wr * wlen_r - wi * wlen_i;
                    wi = wr * wlen_i + wi * wlen_r;
                    wr = nwr;
                }
            }
        }
        double norm = 1.0 / ((double)nfft * win_power);
        acc[0] += (re[0] * re[0] + im[0] * im[0]) * norm;
        for (Py_ssize_t k = 1; k < bins - 1; k++) {
            acc[k] += 2.0 * (re[k] * re[k] + im[k] * im[k]) * norm;
        }
        acc[bins - 1] += (re[bins - 1] * re[bins - 1] + im[bins - 1] * im[bins - 1]) * norm;
        frame_count++;
        if (total_samples < nfft || start > total_samples - nfft - hop) break;
        start += hop;
    }
    if (!invalid && frame_count > 1) {
        double inv = 1.0 / (double)frame_count;
        for (Py_ssize_t k = 0; k < bins; k++) acc[k] *= inv;
    }
    if (!invalid) {
        for (Py_ssize_t k = 0; k < bins; k++) {
            if (!isfinite(acc[k])) { invalid = 1; break; }
        }
    }
    Py_END_ALLOW_THREADS
    if (invalid) {
        free(re); free(im); free(win); free(acc);
        PyErr_SetString(PyExc_ValueError, "Audio contains NaN or infinite samples, or overflowing spectrum");
        return NULL;
    }
    PyObject *out = PyList_New(bins);
    if (out) {
        for (Py_ssize_t k = 0; k < bins; k++) {
            PyObject *val = PyFloat_FromDouble(acc[k]);
            if (!val) { Py_DECREF(out); out = NULL; break; }
            PyList_SET_ITEM(out, k, val);
        }
    }
    free(re); free(im); free(win); free(acc);
    return out;
}

static PyMethodDef methods[] = {
    {"pcm_accumulate", pcm_accumulate, METH_VARARGS, "Accumulate interleaved integer PCM."},
    {"float_stats", float_stats, METH_VARARGS, "Measure one float64 channel with compensated sums."},
    {"pcm_to_planes", pcm_to_planes, METH_VARARGS, "Unpack interleaved integer PCM to float64 planes."},
    {"analyze_channel_dsp", analyze_channel_dsp, METH_VARARGS, "K-weight biquad + 4x Kaiser-sinc true peak."},
    {"stereo_stats", stereo_stats, METH_VARARGS, "Compute stereo L*R, mid^2, and side^2 sums."},
    {"spectrum_fft", spectrum_fft, METH_VARARGS, "Compute averaged one-sided Hann FFT power spectrum."},
    {NULL, NULL, 0, NULL}
};
static struct PyModuleDef module = {PyModuleDef_HEAD_INIT, "_audio_native", NULL, -1, methods};
PyMODINIT_FUNC PyInit__audio_native(void) { return PyModule_Create(&module); }
