"""Unit tests for the offline .als parser (_als_parse) and its tools (offline).

Everything here is offline: no Live, no socket. The fixtures are small synthetic
gzipped .als files built inline so the assertions are exact — including the
fields that are easy to silently mis-read from Live's XML (mute is stored
inverted as the track activator; the master's dynamics usually sit inside a
rack; frozen tracks store phantom clips under FreezeSequencer).
"""

import asyncio
import gzip
from pathlib import Path

import pytest

from ableton_live_mcp.app import mcp
from ableton_live_mcp.tools import offline
from ableton_live_mcp.tools._als_parse import _load

# ── synthetic fixture ────────────────────────────────────────────────

# Two tracks:
#  - "Keys": a MIDI track, muted (Speaker false), color 17, one 4-beat clip with
#    two notes, an Operator instrument, one automation lane, and a frozen clip
#    under FreezeSequencer that must NOT be counted.
#  - "Vox": an audio track, audible, with no clips (unfinished-work lint).
# Master: an Audio Effect Rack holding a Glue Compressor — dynamics inside a
# rack, which the no_master_dynamics lint must still see.
_ALS_XML = (Path(__file__).parent / "fixtures/minimal-set.xml").read_text()


def _write_als(tmp_path, xml, name="Test Set.als"):
    p = tmp_path / name
    p.write_bytes(gzip.compress(xml.encode("utf-8")))
    return str(p)


@pytest.fixture
def als(tmp_path):
    return _write_als(tmp_path, _ALS_XML)


# ── parse layer ──────────────────────────────────────────────────────


def test_parse_basics(als):
    data, err = _load(als)
    assert err is None
    assert data["creator"] == "Ableton Live 12.0"
    assert data["tempo"] == 92.5
    assert len(data["tracks"]) == 2
    assert data["scenes"] == ["Intro", "Drop"]
    assert data["locators"] == [{"time": 16.0, "name": "Verse"}]


def test_tolerant_xml_readers_ignore_nonfinite_numbers():
    from xml.etree import ElementTree as ET

    from ableton_live_mcp.tools._als_xml import _afloat, _aint, _fnum, _inum

    for bad in ("inf", "-inf", "nan"):
        elem = ET.Element("Node", Value=bad, Time=bad)
        assert _fnum(elem, 1.0) == 1.0
        assert _inum(elem, 2) == 2
        assert _afloat(elem, "Time", 3.0) == 3.0
        assert _aint(elem, "Time", 4) == 4


def test_track_mixer_fields(als):
    data, _ = _load(als)
    keys, vox = data["tracks"]
    # Mute is stored inverted as the track activator (Speaker false = muted).
    assert keys["muted"] is True
    assert vox["muted"] is False
    assert keys["soloed"] is False
    assert keys["color_index"] == 17
    assert keys["volume"] == 0.85
    assert keys["pan"] == -0.25
    assert keys["automation_lanes"] == 1
    assert data["master"]["automation_lanes"] == 2


def test_clips_skip_freeze_sequencer(als):
    data, _ = _load(als)
    keys = data["tracks"][0]
    # Only the real session clip counts; the frozen AudioClip must not.
    assert len(keys["clips"]) == 1
    clip = keys["clips"][0]
    assert clip["name"] == "Chords"
    assert clip["is_midi"] is True
    assert clip["length"] == 4.0
    assert clip["note_count"] == 2
    assert [n["pitch"] for n in clip["notes"]] == [60, 60]


def test_master_rack_devices_are_flattened(als):
    data, _ = _load(als)
    kinds = [(d["kind"], d.get("in_rack", False)) for d in data["master"]["devices"]]
    assert ("AudioEffectGroupDevice", False) in kinds
    assert ("GlueCompressor", True) in kinds


# ── error paths ──────────────────────────────────────────────────────


def test_missing_file_error(tmp_path):
    data, err = _load(str(tmp_path / "nope.als"))
    assert data is None
    assert "No file at" in err


def test_not_gzip_error(tmp_path):
    p = tmp_path / "fake.als"
    p.write_bytes(b"plain bytes, not gzip")
    data, err = _load(str(p))
    assert data is None
    assert "not a valid gzip" in err


def test_non_ableton_xml_error(tmp_path):
    p = tmp_path / "other.als"
    p.write_bytes(gzip.compress(b"<Score><Note/></Score>"))
    data, err = _load(str(p))
    assert data is None
    assert "not an Ableton" in err


# ── tools ────────────────────────────────────────────────────────────


def test_als_summary_tool(als):
    out = offline.inspect_als(als, view="summary")
    assert out["tempo"] == 92.5
    assert out["track_count"] == 2
    tracks = {t["name"]: t for t in out["tracks"]}
    assert tracks["Keys"]["muted"] is True
    assert tracks["Vox"]["muted"] is False


def test_als_find_unfinished_tool(als):
    out = offline.inspect_als(als, view="unfinished")
    codes = {i["code"] for i in out["issues"]}
    # The muted MIDI track and empty audio track must be flagged...
    assert "muted_track" in codes
    assert "empty_audio_track" in codes
    # ...but the Glue Compressor inside the master rack counts as dynamics.
    assert "no_master_dynamics" not in codes


def test_als_diff_tool(tmp_path):
    a = _write_als(tmp_path, _ALS_XML, "v1.als")
    b = _write_als(tmp_path, _ALS_XML.replace('Value="92.5"', 'Value="100"'), "v2.als")
    out = offline.als_diff(a, b)
    assert out["changes"]["tempo"] == {"from": 92.5, "to": 100.0}
    assert out["changes"]["tracks_added"] == []
    assert out["changes"]["tracks_removed"] == []


def test_als_diff_preserves_duplicate_and_literal_suffixed_track_names(tmp_path):
    def changes(a, b):
        result = asyncio.run(mcp.call_tool("als_diff", {"path_a": a, "path_b": b}))
        assert not result.isError
        return result.structuredContent["data"]["changes"]

    tracks = "".join(
        f'<MidiTrack><Name><EffectiveName Value="{name}"/></Name><DeviceChain>'
        '<Mixer><Speaker><Manual Value="true"/></Speaker></Mixer>'
        "</DeviceChain></MidiTrack>"
        for name in ("Kick", "Kick", "Kick #2")
    )
    xml = f"<Ableton><LiveSet><Tracks>{tracks}</Tracks></LiveSet></Ableton>"
    a = _write_als(tmp_path, xml, "before.als")
    # Change only the second Kick; the literal Kick #2 must not hide it.
    before, middle, after = xml.split('Value="true"', 2)
    changed = 'Value="true"'.join((before, middle)) + 'Value="false"' + after
    b = _write_als(tmp_path, changed, "after.als")
    out = changes(a, b)
    assert len(out["tracks_modified"]) == 1
    modified = out["tracks_modified"][0]
    assert modified["name"] == "Kick" and modified["occurrence"] == 2
    assert modified["index_a"] == modified["index_b"] == 1
    assert modified["muted"] == {"from": False, "to": True}
    empty = _write_als(tmp_path, "<Ableton><LiveSet><Tracks/></LiveSet></Ableton>", "empty.als")
    removed = changes(a, empty)["tracks_removed"]
    assert len(removed) == len(set(removed)) == 3
    assert "Kick" in removed and "Kick #2" in removed


def test_als_extract_midi_tool(als):
    out = offline.inspect_als(als, view="midi", track_index=0)
    assert out["track"] == "Keys"
    assert len(out["clips"]) == 1
    assert len(out["clips"][0]["notes"]) == 2
    with pytest.raises(ValueError, match="No track at index"):
        offline.inspect_als(als, view="midi", track_index=9)


def test_als_extracts_live12_vst3_vst2_au_and_m4l_device_names(tmp_path):
    xml = """<Ableton Creator="Ableton Live 12.4.16" MinorVersion="12.0_12402"><LiveSet>
      <Tracks>
        <MidiTrack>
          <Name><EffectiveName Value="Drums"/></Name>
          <DeviceChain><DeviceChain><Devices>
            <PluginDevice>
              <UserName Value=""/>
              <PluginDesc>
                <Vst3PluginInfo>
                  <Preset><Vst3Preset><Name Value=""/></Vst3Preset></Preset>
                  <Name Value="TapeComp 3"/>
                </Vst3PluginInfo>
              </PluginDesc>
            </PluginDevice>
            <PluginDevice>
              <UserName Value=""/>
              <PluginDesc>
                <VstPluginInfo><PlugName Value="PolySynth"/></VstPluginInfo>
              </PluginDesc>
            </PluginDevice>
            <AuPluginDevice>
              <UserName Value=""/>
              <PluginDesc>
                <AuPluginInfo><Name Value="VintageTape"/></AuPluginInfo>
              </PluginDesc>
            </AuPluginDevice>
            <MxDeviceAudioEffect>
              <UserName Value=""/>
              <PatchRef><FileRef><Name Value="LFO.amxd"/></FileRef></PatchRef>
            </MxDeviceAudioEffect>
            <MxDeviceMidiEffect>
              <UserName Value=""/>
              <PatchRef><Value><AbletonDefaultPresetRef>
                <FileRef><Path Value="/Library/Max/Shaper.amxd"/></FileRef>
              </AbletonDefaultPresetRef></Value></PatchRef>
            </MxDeviceMidiEffect>
            <AudioEffectGroupDevice>
              <UserName Value="FX Rack"/>
              <Branches><AudioEffectBranch><DeviceChain><Devices>
                <PluginDevice>
                  <UserName Value=""/>
                  <PluginDesc>
                    <Vst3PluginInfo>
                      <Preset><Vst3Preset><Name Value=""/></Vst3Preset></Preset>
                      <Name Value="ParamEQ 3"/>
                    </Vst3PluginInfo>
                  </PluginDesc>
                </PluginDevice>
              </Devices></DeviceChain></AudioEffectBranch></Branches>
            </AudioEffectGroupDevice>
          </Devices></DeviceChain></DeviceChain>
        </MidiTrack>
      </Tracks>
    </LiveSet></Ableton>"""
    als_path = _write_als(tmp_path, xml, "plugins.als")
    summary = offline.inspect_als(als_path, view="summary", refresh=True)
    assert summary["tracks"][0]["devices"] == [
        "TapeComp 3",
        "PolySynth",
        "VintageTape",
        "LFO",
        "Shaper",
        "FX Rack",
        "ParamEQ 3",
    ]


def test_als_decodes_mixer_time_signature_and_skips_disabled_notes_in_key_detection(tmp_path):
    from ableton_live_mcp.tools import keys

    # 303 = 3 * 99 + (7 - 1) -> 7/8 in Ableton Live's encoded mixer TimeSignature/Manual.
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <Ableton MajorVersion="5" MinorVersion="12.0_12049" Creator="Ableton Live 12.4">
      <LiveSet>
        <Tracks>
          <MidiTrack>
            <Name><EffectiveName Value="Keys"/></Name>
            <DeviceChain>
              <MainSequencer><ClipSlotList><ClipSlot><ClipSlot><Value>
                <MidiClip>
                  <CurrentStart Value="0"/><CurrentEnd Value="8"/>
                  <Name Value="Chords"/>
                  <Notes><KeyTracks>
                    <KeyTrack><MidiKey Value="60"/><Notes>
                      <MidiNoteEvent Time="0" Duration="2" Velocity="100" IsEnabled="true"/>
                    </Notes></KeyTrack>
                    <KeyTrack><MidiKey Value="64"/><Notes>
                      <MidiNoteEvent Time="0" Duration="2" Velocity="100"/>
                    </Notes></KeyTrack>
                    <KeyTrack><MidiKey Value="67"/><Notes>
                      <MidiNoteEvent Time="0" Duration="2" Velocity="100"/>
                    </Notes></KeyTrack>
                    <KeyTrack><MidiKey Value="61"/><Notes>
                      <MidiNoteEvent Time="0" Duration="8" Velocity="127" IsEnabled="false"/>
                    </Notes></KeyTrack>
                  </KeyTracks></Notes>
                </MidiClip>
              </Value></ClipSlot></ClipSlot></ClipSlotList></MainSequencer>
              <DeviceChain><Devices/></DeviceChain>
            </DeviceChain>
          </MidiTrack>
        </Tracks>
        <MainTrack>
          <Name><EffectiveName Value="Main"/></Name>
          <DeviceChain>
            <Mixer>
              <Tempo><Manual Value="110.0"/></Tempo>
              <TimeSignature><Manual Value="303"/></TimeSignature>
            </Mixer>
            <DeviceChain><Devices/></DeviceChain>
          </DeviceChain>
        </MainTrack>
      </LiveSet>
    </Ableton>"""
    als_path = _write_als(tmp_path, xml, "meter_and_mute.als")
    summary = offline.inspect_als(als_path, view="summary", refresh=True)
    assert summary["time_signature"] == "7/8"

    data, err = _load(als_path, refresh=True)
    assert err is None
    muted = [n for n in data["tracks"][0]["clips"][0]["notes"] if n.get("mute")]
    assert [n["pitch"] for n in muted] == [61]

    detected = keys.detect_key(scope="als", path=als_path)
    assert detected["note_count"] == 3
    assert detected["key"] == "C major"
