"""Exercise the fixed Ego script with an inert in-process JS SDK double, never a browser or network."""

import json
import shutil
from pathlib import Path

import pytest

from freehand.hybrid.tools_bridge import LOOPBACK_FIXTURE_TITLE, LoopbackButtonAction, Scope, ToolBlocked, ToolBridge


ORIGIN = "http://127.0.0.1:18420"
RECIPE = LoopbackButtonAction(ORIGIN, "Update fixture", "Waiting for action", "Fixture updated")
SCOPE = Scope("local", profile="dedicated", space="approved-fixture", page="p1")


@pytest.mark.parametrize("origin", (
    "https://127.0.0.1:18420", "http://localhost:18420", "http://127.0.0.2:18420",
    "http://127.0.0.1:18420/", "http://127.0.0.1:18420/other", "http://127.0.0.1:18420#x",
    "http://127.0.0.1:18420?next=https://example.org", "http://u@127.0.0.1:18420",
    "http://127.0.0.1.example.org:18420", "http://127.0.0.1:018420", "http://127.0.0.1:80",
))
def test_recipe_rejects_anything_but_exact_loopback_origin(origin):
    with pytest.raises(ToolBlocked, match="exact"):
        LoopbackButtonAction(origin, "Update fixture", "Before", "After")


def test_recipe_rejects_selectors_and_no_op_acceptance():
    for name in ("button[name=Update]", 'Update"]', "Save\nNow", "Send >> nth=0", " padded"):
        with pytest.raises(ToolBlocked, match="plain accessible names"):
            LoopbackButtonAction(ORIGIN, name, "Before", "After")
    with pytest.raises(ToolBlocked, match="distinct"):
        LoopbackButtonAction(ORIGIN, "Update", "Before", "Before")
    assert LoopbackButtonAction(ORIGIN, "开始测试", "未开始", "已完成").button_name == "开始测试"


_FAKE_EGO = r"""
const fs = require("node:fs");
const assert = require("node:assert/strict");
const p = JSON.parse(fs.readFileSync(STATE, "utf8"));
const source = fs.readFileSync(0, "utf8");
assert.deepEqual(process.argv.slice(2), ["nodejs"]);
const c = JSON.parse(source.split("\n")[0].slice("const c = ".length, -1));
assert.equal(c.origin, p.origin);
assert(!/\.(goto|evaluate|cdp|fetch|newPage)\s*\(/.test(source));
p.phases.push(c.phase);
fs.writeFileSync(STATE, JSON.stringify(p));
const tab = {
    targetId: c.phase === "verify" && p.mode === "target_changed" ? "changed-target" : "fixture-target",
    label: "p1", openedBy: p.mode === "human_tab" ? "unknown" : "agent",
    url: p.mode === "other_origin" ? "http://127.0.0.1:19000/" : p.origin + "/",
    title: p.mode === "other_title" ? "Other app" : p.title
};
const page = {
    async info() {
        return p.mode === "dialog" ? {dialog: {type: "confirm"}} : {url: tab.url, title: tab.title};
    },
    async snapshot(options) {
        assert.equal(options.scope, "subtree");
        const header = '[p1 "' + p.title + '"]\n';
        if (options.root === "loc=role:status") {
            if (p.mode === "ambiguous_status") throw Error("duplicate exact status roots");
            const changed = (p.clicks > 0 && p.mode !== "no_effect") || p.mode === "already_complete";
            return header + 'status "' + (changed ? "Fixture updated" : "Waiting for action") + '"\n';
        }
        if (options.root === 'loc=role:button[name="Update fixture"]') {
            assert.equal(c.phase, "before");
            if (p.mode === "ambiguous_button") throw Error("duplicate exact button roots");
            if (p.mode === "unknown_format") return header + "Update fixture (ref 7)\n";
            return header + 'button "Update fixture" [ref=7]\n  text "Update fixture"\n';
        }
        assert.equal(options.root, "@7");
        if ((p.mode === "stale_ref" && c.phase === "click") ||
            (p.mode === "reloaded_document" && c.phase === "verify")) throw Error("document-bound ref expired");
        return header + 'button "Update fixture" [ref=7]\n';
    },
    async click(ref, options) {
        assert.equal(c.phase, "click");
        assert.equal(ref, "@7");
        assert.equal(options.clickCount, 1);
        p.clicks += 1;
        fs.writeFileSync(STATE, JSON.stringify(p));
        if (p.mode === "lost_click_receipt") throw Error("lost receipt after click");
    }
};
tab.page = page;
const space = {id: 1, name: "approved-fixture", profileId: "dedicated", ownership: "agent"};
const task = {async tabs() { return p.mode === "extra_tab" ? [tab, {...tab, label: "p2"}] : [tab]; }};
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
new AsyncFunction("listTaskSpaces", "useTaskSpace", source)(
    async () => [{...space, profileId: p.mode === "wrong_profile" ? "different" : space.profileId}],
    async (id) => { assert.equal(id, space.id); return task; }
).catch(() => { process.exitCode = 1; });
"""


@pytest.fixture
def fake_ego(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed for the local SDK stand-in")
    state = tmp_path / "state.json"
    binary = tmp_path / "ego-fixture-only"
    binary.write_text(f"#!{Path(node).resolve()}\nconst STATE = {json.dumps(str(state))};\n" + _FAKE_EGO,
                      encoding="utf-8")
    binary.chmod(0o700)

    def setup(mode):
        state.write_text(json.dumps(
            {"mode": mode, "phases": [], "clicks": 0, "origin": ORIGIN, "title": LOOPBACK_FIXTURE_TITLE}),
            encoding="utf-8")
        return {"ego": str(binary)}, (lambda: json.loads(state.read_text(encoding="utf-8")))

    return setup


def test_successful_action_has_fresh_postcondition_and_never_replays(tmp_path, fake_ego):
    binaries, observations = fake_ego("ok")
    path = tmp_path / "tools.sqlite"
    bridge = ToolBridge(path, binaries=binaries, artifacts_root=tmp_path)
    token = bridge.acquire("attempt-one", SCOPE)
    with pytest.raises(ToolBlocked, match="fixture"):
        bridge.dispatch(token, "wrong-entry", "ego.loopback_button")
    assert observations()["phases"] == []
    result = bridge.run_loopback_button(token, "approved-action", RECIPE)
    assert result["state"] == "applied" and result["ok"]
    assert not result["replay"]
    assert result["evidence"] == {"source": "ego_fixture", "before": RECIPE.before_status, "after": RECIPE.after_status}
    assert observations()["phases"] == ["before", "click", "verify"]
    assert observations()["clicks"] == 1
    assert not list(tmp_path.glob(f"{token}-*"))
    bridge.release(token)
    bridge.close()

    bridge = ToolBridge(path, binaries=binaries)
    token = bridge.acquire("attempt-one", SCOPE)
    assert bridge.run_loopback_button(token, "approved-action", RECIPE)["replay"]
    with pytest.raises(ToolBlocked, match="reused"):
        bridge.run_loopback_button(
            token, "approved-action", LoopbackButtonAction(ORIGIN, "Different", "Before", "After"))
    assert observations()["clicks"] == 1
    bridge.close()


@pytest.mark.parametrize("mode", (
    "human_tab", "extra_tab", "other_origin", "other_title", "dialog", "wrong_profile",
    "ambiguous_status", "ambiguous_button", "unknown_format", "already_complete",
))
def test_bad_scope_or_ambiguous_preconditions_do_not_click(tmp_path, fake_ego, mode):
    binaries, observations = fake_ego(mode)
    bridge = ToolBridge(tmp_path / "tools.sqlite", binaries=binaries)
    token = bridge.acquire("attempt", SCOPE)
    result = bridge.run_loopback_button(token, "operation", RECIPE)
    assert result["state"] == "blocked" and not result["ok"]
    assert observations()["phases"] == ["before"] and observations()["clicks"] == 0
    assert bridge.run_loopback_button(token, "operation", RECIPE)["replay"]
    bridge.close()


@pytest.mark.parametrize(("mode", "clicks", "phases"), (
    ("stale_ref", 0, ["before", "click"]),
    ("no_effect", 1, ["before", "click", "verify"]),
    ("target_changed", 1, ["before", "click", "verify"]),
    ("reloaded_document", 1, ["before", "click", "verify"]),
    ("lost_click_receipt", 1, ["before", "click"]),
))
def test_uncertain_action_fences_other_mutations_without_retry(tmp_path, fake_ego, mode, clicks, phases):
    binaries, observations = fake_ego(mode)
    path = tmp_path / "tools.sqlite"
    bridge = ToolBridge(path, binaries=binaries)
    token = bridge.acquire("attempt", SCOPE)
    result = bridge.run_loopback_button(token, "operation", RECIPE)
    assert result["state"] == "unknown" and not result["ok"] and "evidence" not in result
    assert observations()["phases"] == phases and observations()["clicks"] == clicks
    with pytest.raises(ToolBlocked, match="separate reconciliation"):
        bridge.release_stopped_observer("attempt")
    bridge.release(token)
    bridge.close()

    bridge = ToolBridge(path, binaries=binaries)
    token = bridge.acquire("attempt", SCOPE)
    replay = bridge.run_loopback_button(token, "operation", RECIPE)
    assert replay["replay"] and replay["state"] == "unknown"
    with pytest.raises(ToolBlocked, match="uncertain effects"):
        bridge.run_loopback_button(token, "repeat-other-id", RECIPE)
    assert observations()["phases"] == phases and observations()["clicks"] == clicks
    bridge.reconcile("operation", "applied" if clicks else "not_applied", "local fixture checked manually")
    bridge.close()


def test_takeover_after_receipt_still_prevents_confirming_or_replaying(tmp_path, fake_ego, monkeypatch):
    binaries, observations = fake_ego("ok")
    bridge = ToolBridge(tmp_path / "tools.sqlite", binaries=binaries)
    token = bridge.acquire("attempt", SCOPE)
    original = bridge._fixture_round

    def monitored(lease, action, scope, recipe, phase, pin=None):
        result = original(lease, action, scope, recipe, phase, pin)
        if phase == "verify":
            bridge.takeover(scope)
        return result

    monkeypatch.setattr(bridge, "_fixture_round", monitored)
    result = bridge.run_loopback_button(token, "operation", RECIPE)
    assert result["state"] == "unknown" and "fenced" in result["reason"]
    with pytest.raises(ToolBlocked, match="manual control"):
        bridge.acquire("another", SCOPE)
    assert observations()["clicks"] == 1
    bridge.close()
