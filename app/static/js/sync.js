/* Collab Board — WebSocket sync client.
   Talks the wire protocol in the README: op messages, per-item
   versions for conflict detection (an update/delete carries the
   item's base_version; creates never conflict), presence and live
   cursors. The server is the source of truth: a local op is
   only "done" when its broadcast echo (matched on op_id) comes back.

   Reconnect: on an unexpected close it retries with exponential
   backoff (1s → 10s cap), then resyncs from the snapshot — the
   README's reconnect flow — so a dropped connection can never lose
   an edit or apply one twice. Ops sent while offline are queued and
   flushed after the resync (with the fresh base_revision).

   Callbacks (all optional, set via `on`):
     welcome({revision, role, presence})   op({revision, by, op})
     stale({op_id, item, current_version}) error({op_id, detail})
     presence({event, user, presence})     cursor({user_id, username, x, y})
     roleChanged(role)                     memberRemoved()
     boardDeleted()                        boardUpdated({revision, board})
     activity({activity})                  status("live"|"reconnecting"|"offline", detail?)
     authFailed({code})  (4401 = signed out / session expired, 4404 = no access)

   Auth: every (re)connect first trades the JWT for a single-use,
   30-second WebSocket ticket (POST /boards/{id}/ws-ticket), so the
   long-lived JWT never goes into a URL.
*/

(function (global) {
  "use strict";

  var MAX_RECONNECT_DELAY_MS = 10000;

  function uid() {
    return "op-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 8);
  }

  function createSyncClient(api, boardId, hooks) {
    hooks = hooks || {};
    var ws = null;
    var token = null;
    var revision = 0;
    var versions = {};              // item_id -> latest known item version
    var role = null;
    var presence = [];
    var connected = false;
    var wantClose = false;          // true when close() was called on purpose
    var reconnectTimer = null;
    var reconnectDelay = 1000;
    var pending = {};               // op_id -> {op, resolve, reject, retries}
    var queued = [];                // ops waiting for a live socket
    var heartbeatTimer = null;

    function emit(name, data) {
      if (typeof hooks[name] === "function") {
        try { hooks[name](data); } catch (e) { /* a hook must never break sync */ }
      }
    }

    function setStatus(state, detail) {
      emit("status", { state: state, detail: detail || "" });
    }

    function wsUrl(ticket) {
      var proto = global.location.protocol === "https:" ? "wss:" : "ws:";
      return proto + "//" + global.location.host + "/ws/boards/" + boardId +
        "?ticket=" + encodeURIComponent(ticket);
    }

    function startHeartbeat() {
      stopHeartbeat();
      heartbeatTimer = global.setInterval(function () {
        if (ws && ws.readyState === 1) {
          try { ws.send(JSON.stringify({ type: "ping" })); } catch (e) { /* socket dying */ }
        }
      }, 25000);
    }

    function stopHeartbeat() {
      if (heartbeatTimer) { global.clearInterval(heartbeatTimer); heartbeatTimer = null; }
    }

    /** Fetch the snapshot and hand the fresh state to the app. */
    function resync() {
      return api.snapshot(boardId).then(function (snap) {
        revision = snap.board.revision;
        role = snap.board.role;
        versions = {};
        (snap.items || []).forEach(trackItem);
        emit("resync", snap);
        return snap;
      });
    }

    function trackItem(item) {
      if (item && item.id != null && item.version != null) { versions[item.id] = item.version; }
    }

    function trackOp(op) {
      if (!op) { return; }
      if (op.kind === "delete") { delete versions[op.item_id]; }
      else { trackItem(op.item); }
    }

    function flushQueue() {
      var items = queued;
      queued = [];
      items.forEach(function (entry) { sendOpNow(entry); });
    }

    function sendOpNow(entry) {
      if (!ws || ws.readyState !== 1) { queued.push(entry); return; }
      pending[entry.op_id] = entry;
      var op = entry.op;
      if (op.kind === "update" || op.kind === "delete") {
        // Conflicts are per item: send the version this edit is based on.
        op = Object.assign({}, op, { base_version: versions[op.item_id] || 0 });
      }
      ws.send(JSON.stringify({ type: "op", op_id: entry.op_id, op: op }));
    }

    /** Send an op; resolves when the broadcast echo confirms it.
        On `stale` (someone else edited the same item first) the client
        rebases on the item the server sent back and retries once. */
    function sendOp(op) {
      return new Promise(function (resolve, reject) {
        sendOpNow({ op_id: uid(), op: op, resolve: resolve, reject: reject, retries: 0 });
      });
    }

    function sendCursor(x, y) {
      if (!ws || ws.readyState !== 1) { return; }
      try { ws.send(JSON.stringify({ type: "cursor", x: x, y: y })); } catch (e) { /* ignore */ }
    }

    function handleMessage(raw) {
      var msg;
      try { msg = JSON.parse(raw); } catch (e) { return; }
      switch (msg.type) {
        case "welcome":
          revision = msg.revision;
          role = msg.role;
          presence = msg.presence || [];
          connected = true;
          reconnectDelay = 1000;
          setStatus("live");
          startHeartbeat();
          emit("welcome", { revision: revision, role: role, presence: presence });
          flushQueue();
          break;
        case "op":
          // The sender matches on op_id; everyone (incl. the sender)
          // applies the op and moves to the new revision.
          revision = msg.revision;
          trackOp(msg.op);
          var entry = msg.op_id && pending[msg.op_id];
          if (entry) { delete pending[msg.op_id]; entry.resolve(msg); }
          emit("op", msg);
          break;
        case "stale": {
          var stale = msg.op_id && pending[msg.op_id];
          if (msg.item) { trackItem(msg.item); }
          emit("stale", msg);
          if (stale) {
            delete pending[msg.op_id];
            if (stale.retries < 1 && msg.item) {
              stale.retries += 1;
              sendOpNow(stale);   // rebased: picks up the item's new version
            } else {
              stale.reject(new Error("edit rejected: item changed (version " + msg.current_version + ")"));
            }
          }
          break;
        }
        case "error": {
          var failed = msg.op_id && pending[msg.op_id];
          if (failed) { delete pending[msg.op_id]; failed.reject(new Error(msg.detail || "op failed")); }
          emit("error", msg);
          break;
        }
        case "presence":
          presence = msg.presence || presence;
          emit("presence", msg);
          break;
        case "cursor":
          emit("cursor", msg);
          break;
        case "role_changed":
          role = msg.role;
          emit("roleChanged", msg.role);
          break;
        case "member_removed":
          emit("memberRemoved", msg);
          break;
        case "board_deleted":
          emit("boardDeleted", msg);
          break;
        case "board_updated":
          revision = msg.revision;
          emit("boardUpdated", msg);
          break;
        case "activity":
          emit("activity", msg);
          break;
        case "session_expired":
          // The server closes with 4401 next; onclose reports it.
          break;
        case "pong":
          break;
        default:
          break;
      }
    }

    function scheduleReconnect() {
      if (wantClose) { return; }
      setStatus("reconnecting", "retrying in " + Math.round(reconnectDelay / 1000) + "s");
      reconnectTimer = global.setTimeout(function () {
        reconnectTimer = null;
        connect();
      }, reconnectDelay);
      reconnectDelay = Math.min(reconnectDelay * 2, MAX_RECONNECT_DELAY_MS);
    }

    function authFailed(code) {
      setStatus("offline", code === 4401 ? "not signed in" : "no access to this board");
      emit("authFailed", { code: code });
    }

    function connect() {
      if (!token) { return; }
      api.wsTicket(boardId).then(function (res) {
        if (wantClose) { return; }
        openSocket(res.ticket);
      }, function (err) {
        if (wantClose) { return; }
        if (err && (err.status === 401 || err.status === 404)) {
          authFailed(err.status === 401 ? 4401 : 4404);
          return;
        }
        scheduleReconnect();
      });
    }

    function openSocket(ticket) {
      try { ws = new WebSocket(wsUrl(ticket)); } catch (e) { scheduleReconnect(); return; }
      ws.onopen = function () { /* welcome confirms the join */ };
      ws.onmessage = function (ev) { handleMessage(ev.data); };
      ws.onerror = function () { /* onclose carries the recovery */ };
      ws.onclose = function (ev) {
        stopHeartbeat();
        connected = false;
        if (wantClose) { setStatus("offline"); return; }
        if (ev.code === 4401 || ev.code === 4404) {
          // Auth / membership failure: reconnecting will not help.
          authFailed(ev.code);
          return;
        }
        scheduleReconnect();
      };
    }

    return {
      /** Open the socket (token from the API client). */
      open: function (jwt) {
        token = jwt;
        wantClose = false;
        // Fresh state first, then the socket (README reconnect flow).
        return resync().then(function () { connect(); });
      },
      close: function () {
        wantClose = true;
        if (reconnectTimer) { global.clearTimeout(reconnectTimer); reconnectTimer = null; }
        stopHeartbeat();
        if (ws) { try { ws.close(); } catch (e) { /* already closed */ } ws = null; }
        connected = false;
        pending = {};
        queued = [];
      },
      sendOp: sendOp,
      sendCursor: sendCursor,
      resync: resync,
      get revision() { return revision; },
      get role() { return role; },
      get presence() { return presence; },
      get connected() { return connected; },
    };
  }

  global.CollabSync = { createSyncClient: createSyncClient };
})(typeof window !== "undefined" ? window : globalThis);
