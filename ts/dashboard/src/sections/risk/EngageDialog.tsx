import { type RefObject, useState } from "react";
import { fetchJson, type Json } from "../../data/api";

const CONFIRM_WORD = "ENGAGE";

function engageKillSwitch(form: HTMLFormElement): Promise<Json> {
  const fields = new FormData(form);
  const read = (name: string) => String(fields.get(name) ?? "").trim();

  return fetchJson("/risk/kill-switch/engage", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ actor_id: read("actor_id"), reason: read("reason"), confirm: read("confirm") }),
  });
}

interface EngageDialogProps {
  dialogRef: RefObject<HTMLDialogElement | null>;
  onEngaged: (result: Json) => void;
}

export function EngageDialog({ dialogRef, onEngaged }: EngageDialogProps) {
  const [message, setMessage] = useState("");

  const submit = async (form: HTMLFormElement) => {
    setMessage("Engaging…");

    try {
      const result = await engageKillSwitch(form);

      setMessage("");
      form.reset();
      dialogRef.current?.close();
      onEngaged(result);
    } catch (error) {
      setMessage(`Failed: ${(error as Error).message}`);
    }
  };

  return (
    <dialog ref={dialogRef} className="engage-dialog" aria-labelledby="engage-title">
      <form
        onSubmit={(event) => {
          event.preventDefault();
          submit(event.currentTarget);
        }}
      >
        <h2 id="engage-title">Engage emergency stop</h2>
        <p>
          This creates the KILL_SWITCH file in the data directory. The risk engine then rejects every
          exposure-increasing order. <strong>It cannot be undone from the dashboard</strong>: a human must remove the
          file and disengage with the quantlab CLI.
        </p>
        <label>
          Your operator id
          <input name="actor_id" required maxLength={100} pattern="[A-Za-z0-9_.@\-]+" autoComplete="username" />
        </label>
        <label>
          Reason (recorded in the audit log)
          <textarea name="reason" required minLength={3} maxLength={500} rows={3} />
        </label>
        <label>
          Type {CONFIRM_WORD} to confirm
          <input name="confirm" required pattern={CONFIRM_WORD} placeholder={CONFIRM_WORD} autoComplete="off" />
        </label>
        <p className="muted">{message}</p>
        <div className="actions">
          <button type="button" className="secondary" onClick={() => dialogRef.current?.close()}>
            Cancel
          </button>
          <button type="submit" className="danger">
            Engage kill switch
          </button>
        </div>
      </form>
    </dialog>
  );
}
