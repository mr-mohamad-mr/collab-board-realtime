"""Property-based tests (Hypothesis).

Example tests pin single points; these state rules over whole input
domains and let Hypothesis hunt for the counterexample:

- ``SyncModel``: a stateful oracle test of ``sync.apply_op``. Random
  sequences of create / update / delete ops from an owner, an editor and
  a viewer, with current, stale, future and missing ``base_version`` /
  ``item_id`` values, run against SQLite and against a plain-dict model
  of the conflict rule. After every step the DB must equal the model,
  the board revision must count exactly the committed ops, and the
  activity feed must have exactly one row per committed op.
- Validation oracles: ``ItemCreate`` accepts an item iff it is inside
  the canvas / color / z rules, and the WS parser turns *any* client
  text into either a ``ClientMessage`` or a ``ValidationError``.
- Token properties: ``decode_token(create_token(...))`` round-trips, and
  any other string (including tampered tokens) raises only ``AuthError``.

This suite found the two bugs fixed in tests/test_input_bounds.py.
"""

from __future__ import annotations

import json
import math
import re
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    consumes,
    initialize,
    invariant,
    multiple,
    rule,
)
from pydantic import ValidationError

from app import database, schemas, security, sync

OWNER, EDITOR, VIEWER = 1, 2, 3
BOARD = 1
FIELDS = ("type", "x", "y", "w", "h", "text", "color", "z")

# --- Strategies -------------------------------------------------------------

coord = st.floats(min_value=0, max_value=schemas.CANVAS_MAX, allow_nan=False)
size = st.floats(
    min_value=0, max_value=schemas.CANVAS_MAX, exclude_min=True, allow_nan=False
)
color = st.from_regex(r"\A#[0-9a-fA-F]{6}\Z")
z_value = st.integers(min_value=-schemas.Z_LIMIT, max_value=schemas.Z_LIMIT)
text = st.text(max_size=60)
# Plain st.integers() rarely leaves the small range; weight the edges a
# client can still send in JSON (JS-unsafe and beyond SQLite's int64).
wide_ints = st.one_of(
    st.integers(),
    st.integers(min_value=2**50, max_value=2**70),
    st.integers(min_value=-(2**70), max_value=-(2**50)),
)

valid_item = st.fixed_dictionaries(
    {
        "type": st.sampled_from(["note", "rect", "text", "circle"]),
        "x": coord,
        "y": coord,
        "w": size,
        "h": size,
        "text": text,
        "color": color,
        "z": z_value,
    }
)
valid_patch = st.fixed_dictionaries(
    {},
    optional={
        "x": coord, "y": coord, "w": size, "h": size,
        "text": text, "color": color, "z": z_value,
    },
)


def _op_msg(op: dict) -> sync.ClientMessage:
    return sync.ClientMessage.model_validate({"type": "op", "op_id": "p", "op": op})


# --- Stateful oracle test of apply_op ---------------------------------------

class SyncModel(RuleBasedStateMachine):
    """The DB must behave exactly like this dict-based model of the
    per-item conflict rule (see the sync.py module docstring)."""

    items = Bundle("items")

    @initialize()
    def setup(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = database.connect(Path(self.tmp.name) / "prop.db")
        for uid, name in ((OWNER, "owner"), (EDITOR, "editor"), (VIEWER, "viewer")):
            self.conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash)"
                " VALUES (?, ?, ?, 'x')",
                (uid, name, name),
            )
        self.conn.execute("INSERT INTO boards (id, owner_id, title) VALUES (1, 1, 'b')")
        for uid, role in ((OWNER, "owner"), (EDITOR, "editor"), (VIEWER, "viewer")):
            self.conn.execute(
                "INSERT INTO board_members (board_id, user_id, role) VALUES (1, ?, ?)",
                (uid, role),
            )
        self.conn.commit()
        self.model: dict[int, dict] = {}  # item id -> fields + version
        self.revision = 0  # committed ops

    def teardown(self) -> None:
        if hasattr(self, "conn"):
            self.conn.close()
            self.tmp.cleanup()

    # -- helpers --

    def _apply(self, user: int, op: dict):
        try:
            return sync.apply_op(self.conn, BOARD, user, _op_msg(op)), None
        except sync.OpError as exc:  # includes StaleOpError / NotMemberError
            return None, exc

    @staticmethod
    def _version_for(current: int, choice: str, raw: int) -> int:
        return {"current": current, "stale": current - 1, "future": current + 1}.get(
            choice, raw
        )

    # -- rules --

    @rule(target=items, user=st.sampled_from([OWNER, EDITOR, VIEWER]), item=valid_item)
    def create(self, user, item):
        result, err = self._apply(user, {"kind": "create", "item": item})
        if user == VIEWER:
            assert isinstance(err, sync.OpError) and result is None
            return multiple()
        assert err is None
        row = result["op"]["item"]
        expected = schemas.ItemCreate(**item).model_dump()
        assert {k: row[k] for k in FIELDS} == expected  # round-trips through SQLite
        assert row["version"] == 1
        self.revision += 1
        assert result["revision"] == self.revision
        self.model[row["id"]] = {**expected, "version": 1}
        return row["id"]

    @rule(
        item_id=st.one_of(items, st.integers(min_value=1, max_value=10_000)),
        user=st.sampled_from([OWNER, EDITOR, VIEWER]),
        choice=st.sampled_from(["current", "stale", "future", "raw"]),
        raw=st.integers(min_value=-3, max_value=50),
        patch=valid_patch,
    )
    def update(self, item_id, user, choice, raw, patch):
        current = self.model.get(item_id, {}).get("version", 1)
        base = self._version_for(current, choice, raw)
        result, err = self._apply(
            user,
            {"kind": "update", "item_id": item_id, "base_version": base, "patch": patch},
        )
        if user == VIEWER or not patch:
            assert isinstance(err, sync.OpError) and not isinstance(err, sync.StaleOpError)
            return
        if item_id not in self.model:
            assert isinstance(err, sync.OpError) and err.detail == "item not found"
            return
        if base != current:
            assert isinstance(err, sync.StaleOpError)
            assert err.current_version == current
            assert err.current_revision == self.revision
            return
        assert err is None
        clean = schemas.ItemUpdate(**patch).model_dump(exclude_unset=True)
        self.model[item_id].update(clean)
        self.model[item_id]["version"] = current + 1
        self.revision += 1
        assert result["revision"] == self.revision
        assert result["op"]["item"]["version"] == current + 1

    @rule(
        item_id=st.one_of(consumes(items), st.integers(min_value=1, max_value=10_000)),
        user=st.sampled_from([OWNER, EDITOR, VIEWER]),
        choice=st.sampled_from(["current", "stale", "future", "raw"]),
        raw=st.integers(min_value=-3, max_value=50),
    )
    def delete(self, item_id, user, choice, raw):
        current = self.model.get(item_id, {}).get("version", 1)
        base = self._version_for(current, choice, raw)
        result, err = self._apply(
            user, {"kind": "delete", "item_id": item_id, "base_version": base}
        )
        if user == VIEWER:
            assert isinstance(err, sync.OpError) and not isinstance(err, sync.StaleOpError)
            return
        if item_id not in self.model:
            assert isinstance(err, sync.OpError) and err.detail == "item not found"
            return
        if base != current:
            assert isinstance(err, sync.StaleOpError)
            return
        assert err is None
        del self.model[item_id]
        self.revision += 1
        assert result == {
            "revision": self.revision,
            "op": {"kind": "delete", "item_id": item_id},
            "activity": result["activity"],
        }

    # -- invariants --

    @invariant()
    def db_matches_model(self):
        if not hasattr(self, "conn"):
            return
        rows = self.conn.execute(
            "SELECT * FROM items WHERE board_id = ? ORDER BY id", (BOARD,)
        ).fetchall()
        actual = {r["id"]: {**{k: r[k] for k in FIELDS}, "version": r["version"]} for r in rows}
        assert actual == self.model

    @invariant()
    def revision_counts_committed_ops(self):
        if not hasattr(self, "conn"):
            return
        board_rev = self.conn.execute(
            "SELECT revision FROM boards WHERE id = ?", (BOARD,)
        ).fetchone()[0]
        feed = self.conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(revision), 0) FROM activity WHERE board_id = ?",
            (BOARD,),
        ).fetchone()
        assert board_rev == self.revision
        assert feed[0] == self.revision  # one feed row per committed op
        assert feed[1] == self.revision  # the newest row carries the current revision


SyncModel.TestCase.settings = settings(
    max_examples=60,
    stateful_step_count=25,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
TestSyncModel = SyncModel.TestCase


# --- Validation oracles ------------------------------------------------------

def _in_item_rules(x, y, w, h, z, color_value) -> bool:
    def in_canvas(v, lo_open=False):
        if math.isnan(v):
            return False
        return (v > 0 if lo_open else v >= 0) and v <= schemas.CANVAS_MAX

    return (
        in_canvas(x) and in_canvas(y) and in_canvas(w, True) and in_canvas(h, True)
        and -schemas.Z_LIMIT <= z <= schemas.Z_LIMIT
        and re.fullmatch(r"#[0-9a-fA-F]{6}", color_value) is not None
    )


any_float = st.floats(allow_nan=True, allow_infinity=True, min_value=None, max_value=None)
near_canvas = st.one_of(
    st.floats(min_value=-5, max_value=schemas.CANVAS_MAX + 5), any_float
)


@settings(max_examples=300, deadline=None)
@given(
    x=near_canvas, y=near_canvas, w=near_canvas, h=near_canvas,
    z=st.one_of(z_value, wide_ints),
    # from_regex with ^...$ also yields "#rrggbb\n" ($ matches before a
    # trailing newline), the near-miss a hand-written list tends to skip.
    color_value=st.one_of(color, st.from_regex(r"^#[0-9a-fA-F]{6}$"), st.text(max_size=8)),
)
def test_item_create_accepts_exactly_the_valid_domain(x, y, w, h, z, color_value):
    payload = {"type": "note", "x": x, "y": y, "w": w, "h": h, "z": z, "color": color_value}
    expected_ok = _in_item_rules(x, y, w, h, z, color_value)
    try:
        item = schemas.ItemCreate(**payload)
    except ValidationError:
        assert not expected_ok
    else:
        assert expected_ok
        # Normalization is idempotent: re-validating the output changes nothing.
        assert schemas.ItemCreate(**item.model_dump()) == item
        assert item.color == color_value.lower()


json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(),
    lambda children: st.lists(children, max_size=4)
    | st.dictionaries(st.text(max_size=10), children, max_size=4),
    max_leaves=12,
)
message_like = st.fixed_dictionaries(
    {"type": st.sampled_from(["op", "cursor", "ping", "nope"])},
    optional={
        "op_id": json_values,
        "op": st.fixed_dictionaries(
            {"kind": st.sampled_from(["create", "update", "delete", "x"])},
            optional={
                "item": json_values, "item_id": json_values,
                "base_version": json_values, "patch": json_values,
            },
        ),
        "x": json_values, "y": json_values,
    },
)


# Near-valid ops: every field is a valid value, null, or an integer of any
# size, so the generator reaches the edges a real client could send.
def _or_edge(valid):
    return st.one_of(valid, st.none(), wide_ints)


edge_op = st.one_of(
    st.fixed_dictionaries({
        "kind": st.just("create"),
        "item": st.fixed_dictionaries(
            {"type": st.just("note"), "x": coord, "y": coord, "w": size, "h": size},
            optional={"z": _or_edge(z_value), "text": _or_edge(text), "color": _or_edge(color)},
        ),
    }),
    st.fixed_dictionaries({
        "kind": st.sampled_from(["update", "delete"]),
        "item_id": _or_edge(st.integers(1, 100)),
        "base_version": _or_edge(st.integers(1, 100)),
        "patch": st.fixed_dictionaries({}, optional={
            "x": _or_edge(coord), "w": _or_edge(size), "text": _or_edge(text),
            "color": _or_edge(color), "z": _or_edge(z_value),
        }),
    }),
)
edge_message = edge_op.map(lambda op: json.dumps({"type": "op", "op_id": "e", "op": op}))


def _storable(value) -> bool:
    """Would sqlite3 bind this into a NOT NULL column without raising?"""
    if value is None:
        return False
    if isinstance(value, int):
        return schemas.SQLITE_INT_MIN <= value <= schemas.SQLITE_INT_MAX
    return True


@settings(max_examples=400, deadline=None)
@given(
    raw=st.one_of(
        st.text(), json_values.map(json.dumps), message_like.map(json.dumps), edge_message
    )
)
def test_ws_parser_only_ever_raises_validation_error(raw):
    """The socket loop catches ValidationError/ValueError and replies
    ``malformed message``; anything else would kill the connection. And
    whatever parses must be storable: apply_op binds it straight into
    SQLite, so an unbindable value there means a dropped socket."""
    try:
        msg = sync.ClientMessage.model_validate_json(raw)
    except ValidationError:
        return
    if msg.op is None:
        return
    for value in (msg.op.item_id, msg.op.base_version):
        assert value is None or _storable(value)
    if msg.op.item is not None:
        assert all(_storable(v) for v in msg.op.item.model_dump().values())
    if msg.op.patch is not None:
        assert all(_storable(v) for v in msg.op.patch.model_dump(exclude_unset=True).values())


# --- Token properties ---------------------------------------------------------

usernames = st.from_regex(r"\A[a-zA-Z0-9_.-]{3,32}\Z")


@settings(max_examples=200, deadline=None)
@given(user_id=st.integers(min_value=1, max_value=schemas.SQLITE_INT_MAX), name=usernames)
def test_token_roundtrip(user_id, name):
    payload = security.decode_token(security.create_token(user_id, name))
    assert payload["sub"] == user_id
    assert payload["username"] == name


@settings(max_examples=300, deadline=None)
@given(
    name=usernames,
    position=st.integers(min_value=0),
    replacement=st.characters(),
)
def test_tampered_token_is_rejected_with_auth_error(name, position, replacement):
    token = security.create_token(7, name)
    i = position % len(token)
    tampered = token[:i] + replacement + token[i + 1:]
    if tampered == token:
        return
    try:
        payload = security.decode_token(tampered)
    except security.AuthError:
        return
    # Base64 padding bits can make a different string decode to the same
    # bytes; then the claims must be the untouched ones.
    assert payload["sub"] == 7 and payload["username"] == name


@settings(max_examples=300, deadline=None)
@given(garbage=st.text())
def test_decode_token_never_raises_anything_but_auth_error(garbage):
    with pytest.raises(security.AuthError):
        security.decode_token(garbage)
