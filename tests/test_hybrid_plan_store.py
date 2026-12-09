"""Offline plan review, scope, and restart fixtures. Nothing here launches an actual worker."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from freehand.hybrid.state import PLAN_LIMIT, StateError, Store


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "workbench.sqlite") as db:
        db.create_project("Research", project_id="p")
        db.create_project("Unrelated", project_id="q")
        yield db


def review(store, plan, decision="approved", **kwargs):
    return store.review_plan(plan["id"], decision, expected_revision=plan["revision"],
                             expected_digest=plan["digest"], **kwargs)


def revise(store, plan, title=None, nodes=None):
    return store.revise_plan(plan["id"], title or plan["title"], nodes or plan["nodes"],
                             expected_revision=plan["revision"], expected_digest=plan["digest"])


def test_review_atomically_materializes_roles_and_dag(store):
    role = store.create_role("p", "Source reviewer")
    nodes = [{"id": "extract", "title": "Extract source facts", "instruction": "Use supplied facts.",
              "parent_id": "report", "priority": 4}, {
        "id": "report", "title": "Review report score", "role_id": role["id"],
        "mode": "manual", "depends_on": ["extract"], "priority": 10,
    }]
    plan = store.create_plan("p", "Evidence", nodes, plan_id="origin",
                             dispatch_options={"workspace": "research/notes", "direct": True})
    assert plan["status"] == "pending" and plan["task_ids"] == {}
    assert not store.board("p")["tasks"] and not store.recovery()["attempts"]
    assert store.create_plan("p", "Evidence", nodes, plan_id="origin",
                             dispatch_options={"workspace": "research/notes", "direct": True}) == plan
    with pytest.raises(StateError):
        store.create_plan("q", "Evidence", nodes, plan_id="origin")
    with pytest.raises(StateError):
        store.create_plan("p", "Evidence", nodes, plan_id="origin", dispatch_options={"workspace": "research/notes"})
    result = review(store, plan)
    ids = result["task_ids"]
    assert review(store, plan) == result  # exact network replay does not duplicate tasks or events
    assert result["status"] == "approved" and set(ids) == {"report", "extract"}
    assert len(set(ids.values())) == 2 and not store.board("q")["tasks"]
    assert not store.recovery()["attempts"]
    board = store.board("p")
    assert board["dependencies"] == [{"task_id": ids["report"], "depends_on": ids["extract"]}]
    assert store.get_task(ids["extract"])["parent_id"] == ids["report"]  # containment is not a dependency
    assert store.get_task(ids["extract"])["priority"] == 4
    assert store.get_task(ids["extract"])["instruction"] == "Use supplied facts."
    assert store.get_task(ids["report"])["plan_node_id"] == "report"
    assert store.get_task(ids["report"])["role_id"] == role["id"]
    reporter = store.get_plan_for_task(ids["report"])
    assert reporter["matches"] and reporter["role_version"] == 1
    assert reporter["node"]["mode"] == "manual"
    assert reporter["dispatch_options"] == {"workspace": "research/notes", "direct": True}
    with pytest.raises(StateError, match="dependency"):
        store.start_attempt(ids["report"], "claude")
    scope = store.get_plan_for_task(ids["extract"])
    with pytest.raises(StateError):
        store.start_attempt(ids["extract"], "claude", phase="plan-worker")
    run = store.start_attempt(ids["extract"], "claude", phase="plan-worker", expected_plan=scope)
    store.apply_event(run["id"], "done", "finished")
    store.verify(ids["extract"], "Read back plotted values.")
    with pytest.raises(StateError):
        store.start_attempt(ids["report"], "claude", phase="plan-worker", expected_plan=reporter)
    assert store.start_attempt(ids["report"], "native", expected_plan=reporter)["task_id"] == ids["report"]


@pytest.mark.parametrize("nodes", [
    [],
    [{"id": "x", "title": "a"}] * (PLAN_LIMIT + 1),
    [{"id": "x", "title": "a"}, {"id": "x", "title": "b"}],
    [{"id": "x", "title": "a", "depends_on": ["missing"]}],
    [{"id": "x", "title": "a", "depends_on": ["x"]}],
    [{"id": "x", "title": "a", "depends_on": ["y"]}, {"id": "y", "title": "b", "depends_on": ["x"]}],
    [{"id": "x", "title": "a", "parent_id": "y"}, {"id": "y", "title": "b", "parent_id": "x"}],
    [{"id": "x", "title": "a", "depends_on": ["y", "y"]}, {"id": "y", "title": "b"}],
    [{"id": "x", "title": "a", "parent_id": "missing"}],
    [{"id": "x", "title": "a", "path": "not allowed by the proposal schema"}],
    [{"id": "x", "title": "a", "mode": "tool"}],
    [{"id": "--", "title": "a"}],
    [{"id": "x", "title": "a", "priority": True}],
    [{"id": "x", "title": "a", "priority": 1001}],
    [{"id": "x", "title": "a", "instruction": "W" * 8001}],
    [{"id": f"node{i}", "title": "a", "instruction": "回" * 8000} for i in range(7)],
])
def test_invalid_graph_cannot_leave_state(store, nodes):
    with pytest.raises(StateError):
        store.create_plan("p", "Invalid", nodes)
    assert not store.list_plans("p") and not store.board("p")["tasks"]
    assert not store.timeline("p")


@pytest.mark.parametrize("options", [{"workspace": "/abs"}, {"workspace": "root/../x"}, {"workspace": "x/"},
                                     {"workspace": "./x"}, {"direct": "true"}, {"runtime": "fake"}])
def test_unsafe_or_noncanonical_dispatch_options_are_rejected(store, options):
    with pytest.raises(StateError):
        store.create_plan("p", "Layout", [{"id": "one", "title": "One"}], dispatch_options=options)
    assert not store.list_plans("p")


def test_stale_digest_and_revisions_cannot_review_other_content(store):
    first = store.create_plan("p", "Plan", [{"id": "one", "title": "One"}])
    second = revise(store, first, title="Updated plan", nodes=[{"id": "one", "title": "New node"}])
    assert second["revision"] == 2 and second["digest"] != first["digest"]
    old = store.get_plan(first["id"], revision=1)
    assert old["status"] == "superseded" and old["nodes"][0]["title"] == "One"
    with pytest.raises(StateError, match="latest revision"):
        review(store, first)
    with pytest.raises(StateError, match="latest revision"):
        review(store, {**second, "digest": first["digest"]})
    assert not store.board("p")["tasks"]
    rejected = review(store, second, "rejected", note="Wrong topic")
    assert rejected["status"] == "rejected" and rejected["review_note"] == "Wrong topic"
    assert rejected["task_ids"] == {} and rejected["nodes"] == second["nodes"]
    assert store.list_plans("p", status="rejected") == [rejected]
    assert review(store, second, "rejected", note="Wrong topic") == rejected
    with pytest.raises(StateError, match="already been reviewed"):
        review(store, second)
    with pytest.raises(StateError, match="immutable"):
        revise(store, second, title="Trying to reopen")


def test_origin_is_same_project_and_pinned_to_the_producing_revision(store):
    origin = store.create_task("p", "Plan from this request", task_id="planner")
    nodes = [{"id": "n", "title": "Use the original subject"}]
    with pytest.raises(StateError, match="outside this project"):
        store.create_plan("q", "wrong project", nodes, origin_task_id=origin["id"])
    first = store.create_plan("p", "Plan", nodes, origin_task_id=origin["id"], expected_origin_revision=1)
    assert first["origin_revision"] == 1 and first["origin_task_id"] == origin["id"]
    store.revise(origin["id"], "Change the subject")
    with pytest.raises(StateError, match="changed before proposal"):
        store.create_plan("p", "Stale worker", nodes, origin_task_id=origin["id"], expected_origin_revision=1)
    with pytest.raises(StateError, match="Origin task changed"):
        review(store, first)
    assert review(store, first, "rejected")["status"] == "rejected"
    second = store.create_plan("p", "New subject", nodes, origin_task_id=origin["id"], expected_origin_revision=2)
    tid = review(store, second)["task_ids"]["n"]
    scope = store.get_plan_for_task(tid)
    assert scope["matches"] and not store.get_plan_for_task(origin["id"])
    store.cancel(origin["id"])
    assert not store.get_plan_for_task(tid)["matches"]
    with pytest.raises(StateError, match="approved current plan"):
        store.start_attempt(tid, "claude", phase="plan-worker", expected_plan=scope)


def test_current_fixed_roles_only_and_changed_roles_require_new_review(store):
    parent = store.create_task("p", "Task")
    local = store.create_role("p", "Local")
    remote = store.create_role("q", "Unrelated")
    temporary = store.create_role("p", "Ephemeral", kind="temporary", task_id=parent["id"])
    archived = store.create_role("p", "Archive this")
    store.archive_role(archived["id"])
    for role_id in (remote["id"], temporary["id"], archived["id"], "missing"):
        with pytest.raises(StateError, match="active fixed"):
            store.create_plan("p", "Role scope", [{"id": "n", "title": "Node", "role_id": role_id}])
    plan = store.create_plan("p", "Use local", [{"id": "n", "title": "Node", "role_id": local["id"]}])
    store.update_role(local["id"], expected_version=1, quality="Second role version")
    with pytest.raises(StateError, match="role changed"):
        review(store, plan)
    current = revise(store, plan)
    assert current["revision"] == 2 and current["role_versions"] == {local["id"]: 2}
    approved = review(store, current)
    tid = approved["task_ids"]["n"]
    scope = store.get_plan_for_task(tid)
    assert scope["matches"] and scope["role_version"] == 2
    store.update_role(local["id"], expected_version=2, quality="Third role version")
    assert not store.get_plan_for_task(tid)["matches"]
    with pytest.raises(StateError, match="approved current plan"):
        store.start_attempt(tid, "claude", phase="plan-worker", expected_plan=scope)
    assert not store.recovery()["attempts"]


def test_manual_scope_is_never_substitutable_and_later_instructions_are_stale(store):
    plan = store.create_plan("p", "Plan", [{"id": "one", "title": "One"}, {"id": "two", "title": "Two"}])
    ids = review(store, plan)["task_ids"]
    one = store.get_plan_for_task(ids["one"])
    assert one["task_id"] == ids["one"]
    with pytest.raises(StateError, match="approved current plan"):
        store.start_attempt(ids["two"], "claude", phase="plan-worker", expected_plan=one)
    store.revise(ids["one"], "New unapproved instruction")
    assert not store.get_plan_for_task(ids["one"])["matches"]
    one = store.get_plan_for_task(ids["one"])
    with pytest.raises(StateError, match="approved current plan"):
        store.start_attempt(ids["one"], "claude", phase="plan-worker", expected_plan=one)
    store.add_dependency(ids["two"], ids["one"])
    assert not store.get_plan_for_task(ids["two"])["matches"]


def test_dispatch_and_verify_recheck_approved_scope_inside_the_transaction(store):
    role = store.create_role("p", "Pinned reviewer")
    nodes = [{"id": "sources", "title": "Sources", "role_id": role["id"]},
             {"id": "conclusion", "title": "Conclusion", "depends_on": ["sources"]}]
    ids = review(store, store.create_plan("p", "Evidence", nodes))["task_ids"]
    source_scope = store.get_plan_for_task(ids["sources"])
    result_scope = store.get_plan_for_task(ids["conclusion"])
    a = store.start_attempt(ids["sources"], "claude", phase="plan-worker", expected_plan=source_scope)["id"]
    store.apply_event(a, "done", "finished")
    store.verify(ids["sources"], "Evidence confirmed", expected_plan=source_scope)
    b = store.start_attempt(ids["conclusion"], "claude", phase="plan-worker", expected_plan=result_scope)["id"]
    store.apply_event(b, "done", "finished")
    store.archive_role(role["id"])
    assert store.get_plan_for_task(ids["conclusion"])["matches"]  # The changed scope is upstream.
    with pytest.raises(StateError, match="dependency no longer"):
        store.verify(ids["conclusion"], "Evidence room", expected_plan=result_scope)
    with pytest.raises(StateError, match="dependency no longer"):
        store.start_attempt(ids["conclusion"], "claude", phase="plan-worker", expected_plan=result_scope)


def test_materialization_failure_rolls_back_tasks_dependencies_and_review(store):
    nodes = [{"id": "first", "title": "First"}, {"id": "last", "title": "Last", "depends_on": ["first"]}]
    plan = store.create_plan("p", "Unit test", nodes)
    initial = store.timeline("p")
    store._db.execute("CREATE TEMP TRIGGER stop_plan BEFORE INSERT ON plan_tasks WHEN NEW.node_id='last' "
                      "BEGIN SELECT RAISE(ABORT,'interrupted'); END")
    with pytest.raises(sqlite3.IntegrityError):
        review(store, plan)
    assert store.get_plan(plan["id"]) == plan
    assert not store.board("p")["tasks"] and not store.board("p")["dependencies"]
    assert store.timeline("p") == initial
    store._db.execute("DROP TRIGGER stop_plan")
    assert len(review(store, plan)["task_ids"]) == 2


def test_concurrent_approvals_materialize_only_once_and_survive_reopen(tmp_path):
    path = tmp_path / "review.sqlite"
    with Store(path) as db:
        project = db.create_project("Test")["id"]
        plan = db.create_plan(project, "Review", [{"id": "one", "title": "One"}])

    def approve(_):
        with Store(path) as db:
            return review(db, plan)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(approve, (1, 2))
    assert first == second and first["status"] == "approved"
    with Store(path) as db:
        assert len(db.board(project)["tasks"]) == 1
        assert len(db.list_plans(project)) == 1
        assert db.get_plan(plan["id"]) == first
        assert db.get_plan_for_task(first["task_ids"]["one"])["matches"]
        assert not db.recovery()["attempts"]


def test_confirmed_same_session_attempt_inherits_only_acknowledged_outer_cursor(store):
    tid = store.create_task("p", "Keep the research thread")["id"]
    scope = {"model": "opus", "account": "personal", "session_id": "exact-session", "phase": "research"}
    a = store.start_attempt(tid, "claude", **scope)["id"]
    first_message = store.post_message("p", "user", "First material", task_id=tid)
    first = store.prepare_context(a, inherit=True)
    assert "baseline" in first and not first["inherited"]
    store.ack_context(first)
    store.apply_event(a, "done", "finished")
    prior = store.post_message("p", "user", "Second material", task_id=tid)
    b = store.start_attempt(tid, "claude", **scope)["id"]
    next_turn = store.prepare_context(b, inherit=True)
    assert next_turn["base_cursor"] is None and next_turn["inherited"] and "baseline" not in next_turn
    updates = {e["cursor"] for e in next_turn["events"]}
    assert prior in updates and first_message not in updates
    store.invalidate_context(b)
    assert "baseline" in store.prepare_context(b, inherit=True)
    with pytest.raises(StateError, match="Stale context"):
        store.ack_context(next_turn)
    store.apply_event(b, "done", "finished")
    c = store.start_attempt(tid, "claude", **scope)["id"]
    assert "baseline" in store.prepare_context(c, inherit=True)  # no ack on the most recent replay
    store.apply_event(c, "done", "finished")
    fresh = {**scope, "session_id": "new-session"}
    d = store.start_attempt(tid, "claude", **fresh)["id"]
    assert "baseline" in store.prepare_context(d, inherit=True)
