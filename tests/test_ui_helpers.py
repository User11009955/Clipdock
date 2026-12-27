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


def _run_js(names, body):
    script = _extract_js_functions(*names) + "\n" + body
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


_PREF_FUNCTIONS = (
    "sanitizePrefs",
    "getPreferenceStorage",
    "loadPrefsFrom",
    "savePrefsTo",
    "buildGlobalPrefs",
    "filterHistoryItems",
)


@unittest.skipUnless(shutil.which("node"), "Node.js is required for JS helper tests")
class LocalStoragePrefsTests(unittest.TestCase):
    def test_load_save_and_validation_of_global_prefs(self):
        result = _run_js(_PREF_FUNCTIONS, r"""
const KEY = 'clipdock_prefs_v1';
const store = new Map();
const storage = {
  getItem(k) { return store.has(k) ? store.get(k) : null; },
  setItem(k, v) { store.set(k, String(v)); },
};
store.set(KEY, JSON.stringify({
  format: 'audio',
  subtitles: true,
  sub_format: 'vtt',
  embed_metadata: false,
  sponsorblock: true,
  format_id: '251',
  subtitle_lang: 'ru',
  start: '00:10',
  end: '00:20',
}));
const loaded = loadPrefsFrom(storage);
const savedOk = savePrefsTo(storage, buildGlobalPrefs('m4a', false, 'ass', true, true, false));
const rawAfterSave = JSON.parse(store.get(KEY));
const subsPrefs = buildGlobalPrefs('subs', true, 'srt', true, false, false);
const invalidFields = sanitizePrefs({
  format: '4k', subtitles: 'yes', sub_format: 'doc', embed_metadata: 0, sponsorblock: null,
});
const partial = sanitizePrefs({ format: 'm4a', subtitles: 'yes', sponsorblock: true });
const nonObject = sanitizePrefs(['video']);
store.set(KEY, '{bad json');
const badJson = loadPrefsFrom(storage);
store.set(KEY, JSON.stringify({ format: 'video' }));
const broken = {
  getItem() { throw new Error('denied'); },
  setItem() { throw new Error('denied'); },
};
const brokenLoad = loadPrefsFrom(broken);
const brokenSave = savePrefsTo(broken, { format: 'video' });
const nullLoad = loadPrefsFrom(null);
const nullSave = savePrefsTo(null, { format: 'video' });
console.log(JSON.stringify({
  loaded, savedOk, rawAfterSave, subsPrefs, invalidFields, partial, nonObject,
  badJson, brokenLoad, brokenSave, nullLoad, nullSave,
}));
""")
        self.assertEqual(result["loaded"], {
            "format": "audio",
            "subtitles": True,
            "sub_format": "vtt",
            "embed_metadata": False,
            "sponsorblock": True,
        })
        self.assertTrue(result["savedOk"])
        self.assertEqual(result["rawAfterSave"], {
            "format": "m4a",
            "subtitles": False,
            "sub_format": "ass",
            "embed_metadata": True,
            "sponsorblock": True,
        })
        self.assertNotIn("format_id", result["rawAfterSave"])
        self.assertNotIn("subtitle_lang", result["rawAfterSave"])
        self.assertEqual(result["subsPrefs"]["format"], "subs")
        self.assertFalse(result["subsPrefs"]["subtitles"])
        self.assertIsNone(result["invalidFields"])
        self.assertEqual(result["partial"], {"format": "m4a", "sponsorblock": True})
        self.assertIsNone(result["nonObject"])
        self.assertIsNone(result["badJson"])
        self.assertIsNone(result["brokenLoad"])
        self.assertFalse(result["brokenSave"])
        self.assertIsNone(result["nullLoad"])
        self.assertFalse(result["nullSave"])

    def test_batch_card_edits_do_not_overwrite_saved_defaults(self):
        result = _run_js(
            (
                "sanitizePrefs",
                "getPreferenceStorage",
                "loadPrefsFrom",
                "savePrefsTo",
                "buildGlobalPrefs",
                "persistBatchPrefs",
                "onBatchPresetChange",
                "setBatchItemFormat",
                "setBatchItemSubs",
                "setBatchItemSubFormat",
            ),
            r"""
const KEY = 'clipdock_prefs_v1';
const store = new Map();
global.localStorage = {
  getItem(k) { return store.has(k) ? store.get(k) : null; },
  setItem(k, v) { store.set(k, String(v)); },
};
store.set(KEY, JSON.stringify({
  format: 'video', subtitles: false, sub_format: 'srt',
  embed_metadata: true, sponsorblock: false,
}));
let batchPreset = {
  format: 'video', subs: false, subFormat: 'srt',
  sponsorblock: false, embedMetadata: true,
};
let batchSubsBeforeSubsMode = false;
const batchOrder = [{
  format: 'video', subs: false, subFormat: 'srt', formatId: null, validationError: '',
}];
function updateBatchCardDom() {}
function setBatchStatus() {}
function readBatchPresetFromUi() {
  batchPreset = {
    format: 'm4a', subs: true, subFormat: 'ass',
    sponsorblock: true, embedMetadata: false,
  };
}
const initial = store.get(KEY);
setBatchItemFormat(0, 'audio');
setBatchItemSubs(0, true);
setBatchItemSubFormat(0, 'vtt');
const afterCardEdit = store.get(KEY);
const cardState = {
  format: batchOrder[0].format,
  subs: batchOrder[0].subs,
  subFormat: batchOrder[0].subFormat,
};
onBatchPresetChange();
const afterPresetChange = JSON.parse(store.get(KEY));
console.log(JSON.stringify({ initial, afterCardEdit, cardState, afterPresetChange }));
""",
        )
        self.assertEqual(result["initial"], result["afterCardEdit"])
        self.assertEqual(result["cardState"], {
            "format": "audio",
            "subs": True,
            "subFormat": "vtt",
        })
        self.assertEqual(result["afterPresetChange"], {
            "format": "m4a",
            "subtitles": True,
            "sub_format": "ass",
            "embed_metadata": False,
            "sponsorblock": True,
        })


@unittest.skipUnless(shutil.which("node"), "Node.js is required for JS helper tests")
class HistorySearchHelperTests(unittest.TestCase):
    def test_filter_history_items_by_title_and_filename_case_insensitive(self):
        result = _run_js(("filterHistoryItems",), r"""
const items = [
  { id: 'a', title: 'Alpha Trailer', filename: 'alpha.mp4' },
  { id: 'b', title: 'Beta Clip', filename: 'BETA_1080.MP4' },
  { id: 'c', title: 'Gamma', filename: 'g.mp4' },
];
const ids = (query) => filterHistoryItems(items, query).map(x => x.id);
console.log(JSON.stringify({
  alpha: ids('ALPHA'),
  filename: ids('beta_1080'),
  title: ids('gamma'),
  empty: ids(''),
  spaces: ids('   '),
  none: ids('missing'),
  nullQuery: ids(null),
  nullItems: filterHistoryItems(null, 'x'),
}));
""")
        self.assertEqual(result["alpha"], ["a"])
        self.assertEqual(result["filename"], ["b"])
        self.assertEqual(result["title"], ["c"])
        self.assertEqual(result["empty"], ["a", "b", "c"])
        self.assertEqual(result["spaces"], ["a", "b", "c"])
        self.assertEqual(result["none"], [])
        self.assertEqual(result["nullQuery"], ["a", "b", "c"])
        self.assertEqual(result["nullItems"], [])


class TemplateUiTests(unittest.TestCase):
    def test_enter_to_fetch_hint_removed(self):
        text = _TEMPLATE.read_text(encoding="utf-8")
        self.assertNotIn("Enter to fetch", text)
        self.assertNotIn("kbd-hint", text)

    def test_settings_button_is_prominent_and_history_controls_exist(self):
        text = _TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("settings-btn", text)
        for marker in (
            'id="historySearch"',
            'id="historyClearToggle"',
            'id="historyClearRange"',
            'id="historySelectToggle"',
            'id="historySelectBar"',
            "Copy URL",
            "Delete selected",
            "Select all",
            'id="customFilename"',
            "Auto (video title)",
            "batch-rename-chip",
            ">Rename<",
        ):
            self.assertIn(marker, text)


if __name__ == "__main__":
    unittest.main()
