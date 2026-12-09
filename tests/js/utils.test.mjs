import test from "node:test";
import assert from "node:assert/strict";
import { isBlankSession, sortedSessions } from "../../web/static/js/utils.js";


test("a blank active session is reused instead of duplicated", () => {
  assert.equal(isBlankSession(null), false);
  assert.equal(isBlankSession({ title: "New chat", message_count: 0, messages: [] }), true);
  assert.equal(isBlankSession({ title: "Renamed but empty", message_count: 0, messages: [] }), true);
  assert.equal(isBlankSession({ message_count: 1, messages: [] }), false);
  assert.equal(isBlankSession({ message_count: 1, messages: [{ role: "user" }] }), false);
});


test("session sorting is newest-first and does not mutate the bootstrap array", () => {
  const original = [
    { id: "older", updated_at: "2026-12-01T00:00:00+00:00" },
    { id: "newer", updated_at: "2026-12-02T00:00:00+00:00" },
  ];
  const sorted = sortedSessions(original);
  assert.deepEqual(sorted.map((session) => session.id), ["newer", "older"]);
  assert.deepEqual(original.map((session) => session.id), ["older", "newer"]);
});


import { completedSessionIds } from "../../web/static/js/utils.js";


test("only newly arrived assistant replies become unread candidates", () => {
  const previous = [
    { id: "chat", message_count: 1, last_message_id: 1, last_message_role: "user" },
    { id: "old", message_count: 2, last_message_id: 2, last_message_role: "assistant" },
  ];
  const next = [
    { id: "chat", message_count: 2, last_message_id: 2, last_message_role: "assistant" },
    { id: "old", message_count: 2, last_message_id: 2, last_message_role: "assistant" },
    { id: "new", message_count: 2, last_message_id: 2, last_message_role: "assistant" },
  ];
  assert.deepEqual(completedSessionIds(previous, next), ["chat"]);
  assert.deepEqual(completedSessionIds(next, next), []);
});


test("a new session is not mistaken for an unread reply on bootstrap", () => {
  const sessions = [{ id: "first", message_count: 2, last_message_id: 2, last_message_role: "assistant" }];
  assert.deepEqual(completedSessionIds([], sessions), []);
});


test("display-only command answers do not create reply notifications", () => {
  const previous = [{ id: "help", message_count: 0, last_message_id: null, last_message_role: "" }];
  const next = [{
    id: "help", message_count: 2, last_message_id: 2, last_message_role: "assistant",
    last_message_display_only: true,
  }];
  assert.deepEqual(completedSessionIds(previous, next), []);
});
