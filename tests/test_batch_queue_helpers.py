import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TEMPLATE = Path(_REPO_ROOT) / "templates" / "index.html"


def _extract_js_functions(*names):
    text = _TEMPLATE.read_text(encoding="utf-8")
    parts = []
    for name in names:
        match = re.search(rf"function {re.escape(name)}\([^)]*\)\s*\{{.*?\n    \}}", text, re.S)
        if not match:
            raise AssertionError(f"JS function {name} not found in template")
        parts.append(match.group(0))
    return "\n".join(parts)


def _run_js(body, extra_functions=()):
    helpers = _extract_js_functions(
        "normalizeBatchUrl",
        "createBatchItem",
        "syncBatchItems",
        "applyBatchPreset",
        "parseTimestamp",
        "validateBatchItem",
        "buildBatchDownloadPayload",
        *extra_functions,
    )
    script = helpers + "\n" + body
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr or proc.stdout)
    return json.loads(proc.stdout.strip()) if proc.stdout.strip() else None


@unittest.skipUnless(shutil.which("node"), "Node.js is required for JS helper tests")
class BatchQueueHelperTests(unittest.TestCase):
    def test_sync_urls_and_cards_preserves_individual_settings(self):
        result = _run_js(r"""
const preset = { format: 'video', subs: false, subFormat: 'srt', sponsorblock: false, embedMetadata: true };
const map = new Map();
let ordered = syncBatchItems(map, ['https://a', 'https://b'], preset);
ordered[0].format = 'audio';
ordered[0].subs = true;
ordered[0].subFormat = 'vtt';
ordered[0].trim = true;
ordered[0].start = '00:10';
ordered[0].end = '00:20';
ordered[1].formatId = '299';
ordered[1].trim = true;
ordered[1].start = '1';
ordered[1].end = '2';
const aRef = map.get('https://a');
const bRef = map.get('https://b');
ordered = syncBatchItems(map, ['https://b', 'https://a', 'https://c', 'https://a'], {
  format: 'm4a', subs: true, subFormat: 'ass', sponsorblock: false, embedMetadata: true,
});
const out = {
  keys: ordered.map(x => x.url),
  aPreserved: ordered[1] === aRef && aRef.format === 'audio' && aRef.subFormat === 'vtt' && aRef.subs === true && aRef.trim === true && aRef.start === '00:10',
  bPreserved: ordered[0] === bRef && bRef.format === 'video' && bRef.formatId === '299' && bRef.trim === true,
  cInherits: ordered[2].format === 'm4a' && ordered[2].subs === true && ordered[2].subFormat === 'ass' && ordered[2].trim === false && ordered[2].formatId === null,
};
ordered = syncBatchItems(map, ['https://c', 'https://b'], preset);
out.afterRemoveSize = map.size;
out.aRemoved = !map.has('https://a');
out.cPreserved = map.get('https://c') === ordered[0] && ordered[0].subFormat === 'ass';
out.bPreservedAfter = map.get('https://b') === ordered[1] && ordered[1].formatId === '299';
console.log(JSON.stringify(out));
""")
        self.assertEqual(result["keys"], ["https://b", "https://a", "https://c"])
        self.assertTrue(result["aPreserved"])
        self.assertTrue(result["bPreserved"])
        self.assertTrue(result["cInherits"])
        self.assertEqual(result["afterRemoveSize"], 2)
        self.assertTrue(result["aRemoved"])
        self.assertTrue(result["cPreserved"])
        self.assertTrue(result["bPreservedAfter"])

    def test_apply_to_all_updates_format_and_subtitles(self):
        result = _run_js(r"""
const preset = { format: 'video', subs: false, subFormat: 'srt', sponsorblock: false, embedMetadata: true };
const map = new Map();
const items = syncBatchItems(map, ['https://v', 'https://a', 'https://s'], preset);
items[0].format = 'video';
items[0].formatId = '400';
items[1].format = 'audio';
items[1].formatId = '999';
items[2].format = 'subs';
items[2].subs = true;
applyBatchPreset(map, { format: 'video', subs: true, subFormat: 'vtt' });
const first = [...map.values()].map(x => ({ format: x.format, formatId: x.formatId, subs: x.subs, subFormat: x.subFormat }));
applyBatchPreset(map, { format: 'audio', subs: false, subFormat: 'ass' });
const second = [...map.values()].map(x => ({ format: x.format, formatId: x.formatId, subs: x.subs, subFormat: x.subFormat }));
console.log(JSON.stringify({ first, second }));
""")
        self.assertEqual(
            result["first"],
            [
                {"format": "video", "formatId": "400", "subs": True, "subFormat": "vtt"},
                {"format": "video", "formatId": None, "subs": True, "subFormat": "vtt"},
                {"format": "video", "formatId": None, "subs": True, "subFormat": "vtt"},
            ],
        )
        self.assertEqual(
            result["second"],
            [
                {"format": "audio", "formatId": None, "subs": False, "subFormat": "ass"},
                {"format": "audio", "formatId": None, "subs": False, "subFormat": "ass"},
                {"format": "audio", "formatId": None, "subs": False, "subFormat": "ass"},
            ],
        )

    def test_apply_info_does_not_reset_manual_batch_edits(self):
        result = _run_js(r"""
const item = createBatchItem('https://race', { format: 'video', subs: false, subFormat: 'srt' });
item.format = 'audio';
item.subs = true;
item.subFormat = 'vtt';
item.trim = true;
item.start = '00:10';
item.end = '00:20';
applyBatchInfo(item, {
  title: 'Loaded title',
  thumbnail: 'https://img.example/thumb.jpg',
  uploader: 'Uploader',
  duration: 120,
  formats: [{ id: '299', label: '1080p' }],
  subtitles: [{ code: 'ru', kind: 'manual', name: 'Russian' }],
});
const trim = computeTrimState(item.start, item.end, item.duration);
console.log(JSON.stringify({
  infoStatus: item.infoStatus,
  title: item.title,
  format: item.format,
  subs: item.subs,
  subFormat: item.subFormat,
  trim: item.trim,
  start: item.start,
  end: item.end,
  duration: item.duration,
  trimStart: trim.start,
  trimEnd: trim.end,
  tracks: item.tracks.length,
  selectedSubIdx: item.selectedSubIdx,
}));
""", extra_functions=("isRuCode", "isEnCode", "pickDefaultSubtitleIndex", "applyBatchInfo", "parseTrimSeconds", "computeTrimState"))
        self.assertEqual(
            result,
            {
                "infoStatus": "ready",
                "title": "Loaded title",
                "format": "audio",
                "subs": True,
                "subFormat": "vtt",
                "trim": True,
                "start": "00:10",
                "end": "00:20",
                "duration": 120,
                "trimStart": 10,
                "trimEnd": 20,
                "tracks": 1,
                "selectedSubIdx": 0,
            },
        )

    def test_trim_slider_state_moves_and_clamps(self):
        result = _run_js(r"""
const empty = computeTrimState('', '', 100);
const valid = computeTrimState('00:10', '00:40', 100);
const outOfRange = computeTrimState('90', '200', 100);
const swapped = computeTrimState('80', '20', 100);
const zero = computeTrimState('10', '20', 0);
const hourly = computeTrimState('', '', 3600);
const startMove = moveTrimStart('00:10', '00:40', 100, 35);
const startClamp = moveTrimStart('00:10', '00:40', 100, 90);
const startZero = moveTrimStart('', '', 100, 0);
const endMove = moveTrimEnd('00:10', '00:40', 100, 15);
const endClamp = moveTrimEnd('00:10', '00:40', 100, 5);
const endFull = moveTrimEnd('', '', 100, 100);
const tinyStart = moveTrimStart('', '', 1, 1);
const tinyEnd = moveTrimEnd('', '', 1, 0);
const els = {
  start: { style: {} }, end: { style: {} }, fill: { style: {} },
  clip: {}, min: {}, max: {},
};
applyTrimTrackVisual(els, valid);
console.log(JSON.stringify({
  empty, valid, outOfRange, swapped, zero,
  hourlyHours: hourly.useHours,
  startMove: [startMove.start, startMove.end],
  startClamp: [startClamp.start, startClamp.end],
  startZero: [startZero.start, startZero.end],
  endMove: [endMove.start, endMove.end],
  endClamp: [endClamp.start, endClamp.end],
  endFull: [endFull.start, endFull.end],
  tinyStart: [tinyStart.start, tinyStart.end],
  tinyEnd: [tinyEnd.start, tinyEnd.end],
  dom: {
    left: els.fill.style.left,
    width: els.fill.style.width,
    clip: els.clip.textContent,
    min: els.min.textContent,
    max: els.max.textContent,
  },
}));
""", extra_functions=("fmtTimestamp", "parseTrimSeconds", "computeTrimState", "moveTrimStart", "moveTrimEnd", "applyTrimTrackVisual"))
        self.assertEqual(
            result["empty"],
            {"duration": 100, "start": 0, "end": 100, "leftPct": 0, "rightPct": 100, "clip": 100, "useHours": False},
        )
        self.assertEqual(
            result["valid"],
            {"duration": 100, "start": 10, "end": 40, "leftPct": 10, "rightPct": 40, "clip": 30, "useHours": False},
        )
        self.assertEqual((result["outOfRange"]["start"], result["outOfRange"]["end"]), (90, 100))
        self.assertEqual((result["swapped"]["start"], result["swapped"]["end"]), (20, 20))
        self.assertEqual(result["zero"]["duration"], 0)
        self.assertTrue(result["hourlyHours"])
        self.assertEqual(result["startMove"], [35, 40])
        self.assertEqual(result["startClamp"], [39, 40])
        self.assertEqual(result["startZero"], [0, 100])
        self.assertEqual(result["endMove"], [10, 15])
        self.assertEqual(result["endClamp"], [10, 11])
        self.assertEqual(result["endFull"], [0, 100])
        self.assertEqual(result["tinyStart"], [0, 1])
        self.assertEqual(result["tinyEnd"], [0, 1])
        self.assertEqual(
            result["dom"],
            {
                "left": "10%",
                "width": "30%",
                "clip": "Clip: 00:30",
                "min": "00:00",
                "max": "01:40",
            },
        )

    def test_download_all_aborts_whole_batch_when_any_trim_invalid(self):
        result = _run_js(r"""
const preset = { format: 'video', subs: false, subFormat: 'srt', sponsorblock: false, embedMetadata: true };
const good = createBatchItem('https://good', preset);
good.trim = true;
good.start = '00:10';
good.end = '00:20';
const bad = createBatchItem('https://bad', preset);
bad.trim = true;
bad.start = '02:00';
bad.end = '01:00';
let batchOrder = [good, bad];
let started = 0;
let lastStatus = '';
function startBatchItemDownload(item) { started += 1; item.status = 'queued'; }
function updateBatchCardDom() {}
function renderBatchQueue() {}
function setBatchStatus(text, kind) { lastStatus = `${text}|${kind || ''}`; }
downloadBatchAll();
console.log(JSON.stringify({
  started,
  goodStatus: good.status,
  goodError: good.validationError,
  badError: bad.validationError,
  lastStatus,
}));
""", extra_functions=("downloadBatchAll",))
        self.assertEqual(result["started"], 0)
        self.assertEqual(result["goodStatus"], "idle")
        self.assertEqual(result["goodError"], "")
        self.assertEqual(result["badError"], "Trim start must be before trim end")
        self.assertEqual(result["lastStatus"], "1 card need attention|error")

    def test_batch_payload_includes_custom_filename_only_when_set(self):
        result = _run_js(r"""
const preset = { format: 'video', subs: false, subFormat: 'srt', sponsorblock: false, embedMetadata: true };
const item = createBatchItem('https://video', preset);
item.infoStatus = 'ready';
item.title = 'Video Title';
const autoPayload = buildBatchDownloadPayload(item, preset);
item.customFilename = '  My Custom Name  ';
const customPayload = buildBatchDownloadPayload(item, preset);
item.customFilename = '   ';
const blankPayload = buildBatchDownloadPayload(item, preset);
console.log(JSON.stringify({ autoPayload, customPayload, blankPayload }));
""")
        self.assertNotIn("filename", result["autoPayload"])
        self.assertEqual(result["customPayload"]["filename"], "My Custom Name")
        self.assertNotIn("filename", result["blankPayload"])

    def test_apply_batch_info_preserves_custom_filename_and_first_rename_prefills(self):
        result = _run_js(
            r"""
const preset = { format: 'video', subs: false, subFormat: 'srt', sponsorblock: false, embedMetadata: true };
const typed = createBatchItem('https://typed', preset);
typed.customFilename = 'Manual Name';
applyBatchInfo(typed, { title: 'Loaded Title', thumbnail: '', uploader: '', duration: 12, formats: [], subtitles: [] });

const prefilled = createBatchItem('https://prefill', preset);
prefilled.title = 'Loaded Title';
prefilled.infoStatus = 'ready';
let batchOrder = [prefilled];
function updateBatchCardDom() {}
toggleBatchRename(0);
const afterOpen = prefilled.customFilename;
toggleBatchRename(0);
prefilled.customFilename = '';
toggleBatchRename(0);
const afterReopen = prefilled.customFilename;
console.log(JSON.stringify({
  typedCustom: typed.customFilename,
  typedTitle: typed.title,
  afterOpen,
  afterReopen,
  renameOpen: prefilled.renameOpen,
}));
""",
            extra_functions=(
                "applyBatchInfo",
                "pickDefaultSubtitleIndex",
                "isRuCode",
                "isEnCode",
                "hasBatchCustomFilename",
                "toggleBatchRename",
            ),
        )
        self.assertEqual(result["typedCustom"], "Manual Name")
        self.assertEqual(result["typedTitle"], "Loaded Title")
        self.assertEqual(result["afterOpen"], "Loaded Title")
        self.assertEqual(result["afterReopen"], "")
        self.assertTrue(result["renameOpen"])

    def test_build_individual_payloads_and_trim_validation(self):
        result = _run_js(r"""
const preset = { format: 'video', subs: true, subFormat: 'srt', sponsorblock: true, embedMetadata: true };
const video = createBatchItem('https://video', preset);
video.infoStatus = 'ready';
video.title = 'Video A';
video.format = 'video';
video.formatId = '299';
video.trim = true;
video.start = '00:10';
video.end = '00:40';
video.subs = true;
video.subFormat = 'vtt';
video.tracks = [{ code: 'ru', kind: 'manual' }, { code: 'en', kind: 'auto' }];
video.selectedSubIdx = 1;

const audio = createBatchItem('https://audio', preset);
audio.infoStatus = 'ready';
audio.title = 'Audio B';
audio.format = 'audio';
audio.formatId = '299';
audio.trim = true;
audio.start = '5';
audio.end = '10';
audio.subs = false;

const subs = createBatchItem('https://subs', preset);
subs.infoStatus = 'ready';
subs.title = 'Subs C';
subs.format = 'subs';
subs.subFormat = 'ass';
subs.trim = true;
subs.start = '1';
subs.end = '2';
subs.tracks = [{ code: 'de', kind: 'auto' }];
subs.selectedSubIdx = 0;

const pending = createBatchItem('https://pending', preset);
pending.infoStatus = 'loading';
pending.title = 'Stale title';
pending.format = 'video';
pending.formatId = '1080p';

const fullRange = createBatchItem('https://full-range', preset);
fullRange.infoStatus = 'ready';
fullRange.title = 'Full range';
fullRange.format = 'video';
fullRange.duration = 100;
fullRange.trim = true;
fullRange.start = '00:00';
fullRange.end = '01:40';

const partialBoundary = createBatchItem('https://partial-boundary', preset);
partialBoundary.infoStatus = 'ready';
partialBoundary.title = 'Partial';
partialBoundary.format = 'video';
partialBoundary.duration = 100;
partialBoundary.trim = true;
partialBoundary.start = '00:00';
partialBoundary.end = '00:40';

const payloads = [video, audio, subs, pending].map(item => buildBatchDownloadPayload(item, preset));
const rangePayloads = [fullRange, partialBoundary].map(item => buildBatchDownloadPayload(item, preset));
const validation = [
  Object.assign(createBatchItem('https://bad1', preset), { trim: true, start: 'abc', end: '10' }),
  Object.assign(createBatchItem('https://bad2', preset), { trim: true, start: '20', end: '10' }),
  Object.assign(createBatchItem('https://ok', preset), { trim: true, start: '00:05', end: '00:10' }),
].map(validateBatchItem);
console.log(JSON.stringify({ payloads, rangePayloads, validation }));
""")
        payloads = result["payloads"]
        self.assertEqual(
            payloads[0],
            {
                "url": "https://video",
                "format": "video",
                "format_id": "299",
                "title": "Video A",
                "start": "00:10",
                "end": "00:40",
                "subtitles": True,
                "sub_format": "vtt",
                "subtitle_lang": "en",
                "subtitle_kind": "auto",
                "sponsorblock": True,
                "embed_metadata": True,
            },
        )
        self.assertEqual(payloads[1]["format"], "audio")
        self.assertIsNone(payloads[1]["format_id"])
        self.assertEqual(payloads[1]["title"], "Audio B")
        self.assertEqual((payloads[1]["start"], payloads[1]["end"]), ("5", "10"))
        self.assertFalse(payloads[1]["subtitles"])
        self.assertEqual(payloads[2]["format"], "subs")
        self.assertIsNone(payloads[2]["format_id"])
        self.assertTrue(payloads[2]["subtitles"])
        self.assertEqual((payloads[2]["start"], payloads[2]["end"]), ("", ""))
        self.assertEqual(payloads[2]["sub_format"], "ass")
        self.assertEqual(payloads[2]["subtitle_lang"], "de")
        self.assertEqual(payloads[2]["subtitle_kind"], "auto")
        self.assertEqual(payloads[3]["format"], "video")
        self.assertIsNone(payloads[3]["format_id"])
        self.assertEqual(payloads[3]["title"], "")
        self.assertEqual((result["rangePayloads"][0]["start"], result["rangePayloads"][0]["end"]), ("", ""))
        self.assertEqual((result["rangePayloads"][1]["start"], result["rangePayloads"][1]["end"]), ("00:00", "00:40"))
        self.assertEqual(result["validation"], ["Invalid trim start time", "Trim start must be before trim end", ""])


if __name__ == "__main__":
    unittest.main()
