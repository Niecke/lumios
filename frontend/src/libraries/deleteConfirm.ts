// deleteConfirm.ts — two-step delete of a gallery card on the library list.
//
// The first click on delete only asks ("Delete?"); the gallery is deleted by
// the confirm button alone. Cancel or a click outside the card goes back.

export type DeleteConfirmState = "idle" | "confirming";
export type DeleteConfirmEvent = "delete" | "confirm" | "cancel" | "outside";

export function nextDeleteConfirm(
  state: DeleteConfirmState,
  event: DeleteConfirmEvent
): { state: DeleteConfirmState; deleteNow: boolean } {
  if (state === "idle") {
    return { state: event === "delete" ? "confirming" : "idle", deleteNow: false };
  }
  switch (event) {
    case "confirm":
      return { state: "confirming", deleteNow: true };
    case "cancel":
    case "outside":
      return { state: "idle", deleteNow: false };
    default:
      return { state, deleteNow: false };
  }
}
