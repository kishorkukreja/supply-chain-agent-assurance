// A run that ends with nothing written must not look like a success.

/**
 * If nothing keeps the event loop alive and no end was reported, Node would exit 0 in silence. Call the returned
 * function once a result or an error has been written, so that a normal end stays quiet.
 */
export function watchForSilentEnd(what: string): () => void {
  let reported = false;
  process.once("beforeExit", () => {
    if (!reported) {
      process.stderr.write(`${what} ended without a result. A change may already have been sent, so a person must check.\n`);
      process.exit(1);
    }
  });
  return () => {
    reported = true;
  };
}
