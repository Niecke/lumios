import { test } from "node:test";
import assert from "node:assert/strict";
import { nextDeleteConfirm } from "../src/libraries/deleteConfirm.ts";

test("first delete click only asks, the confirm button deletes", () => {
  const asked = nextDeleteConfirm("idle", "delete");
  assert.deepEqual(asked, { state: "confirming", deleteNow: false });
  assert.deepEqual(nextDeleteConfirm(asked.state, "confirm"), {
    state: "confirming",
    deleteNow: true,
  });
});

test("cancel and a click outside restore the card without deleting", () => {
  for (const event of ["cancel", "outside"] as const) {
    assert.deepEqual(nextDeleteConfirm("confirming", event), { state: "idle", deleteNow: false });
  }
});

test("nothing deletes without the question first", () => {
  for (const event of ["confirm", "cancel", "outside"] as const) {
    assert.deepEqual(nextDeleteConfirm("idle", event), { state: "idle", deleteNow: false });
  }
  assert.deepEqual(nextDeleteConfirm("confirming", "delete"), {
    state: "confirming",
    deleteNow: false,
  });
});
