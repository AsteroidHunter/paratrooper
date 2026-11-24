// How a Try Again avoids uploading the same photo twice.
//
// An upload's key is kept with the file it came from, and a retry sends that
// key again while the photo is still in the store: the upload answer's
// expires_in, less a margin for the worker to fetch it. The worker never
// deletes a staged photo (uploads.py), so a key can go into a second job.
// Pure, so it runs under node; main.ts holds the wiring.

/** A photo already in the server's store, and until when this device will
 *  send its key again rather than upload it anew (a Date.now() time). */
export interface StagedUpload {
  key: string;
  until: number;
}

/** How long before the store's own expiry a key stops being reused: the worker
 *  reads the photo only when the job runs, which can be after a wake from
 *  sleep and a queue ahead of it. */
export const REUSE_MARGIN_MS = 15 * 60 * 1000;

/** The reuse deadline for an upload started at ``uploadedAt``, from the
 *  answer's ``expires_in`` (seconds), or null when the answer gave no usable
 *  number (an older server): then nothing is reused. */
export function stagedUntil(uploadedAt: number, expiresIn: unknown): number | null {
  if (typeof expiresIn !== "number" || !Number.isFinite(expiresIn) || expiresIn <= 0) return null;
  const until = uploadedAt + expiresIn * 1000 - REUSE_MARGIN_MS;
  return until > uploadedAt ? until : null;
}

/** The key to send again for a file, or null to upload it. */
export function reusableKey(staged: StagedUpload | undefined, now: number): string | null {
  if (!staged || typeof staged.key !== "string" || !staged.key) return null;
  return now < staged.until ? staged.key : null;
}
