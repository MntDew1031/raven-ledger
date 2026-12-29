/**
 * Serializes edits per resource, and keeps a failed edit blocking approval until
 * a later edit succeeds. Registering an edit is synchronous, including on blur.
 */
export class PendingEdits {
  #pending = new Map<string, Promise<void>>();
  #errors = new Map<string, unknown>();

  hasPending(key?: string): boolean {
    return key === undefined ? this.#pending.size > 0 : this.#pending.has(key);
  }

  failed(key: string): boolean {
    return this.#errors.has(key);
  }

  enqueue(key: string, operation: () => Promise<void>): Promise<void> {
    const previous = this.#pending.get(key) ?? Promise.resolve();
    const result = previous.catch(() => {}).then(operation);
    this.#pending.set(key, result);
    void result.then(
      () => {
        if (this.#pending.get(key) === result) {
          this.#pending.delete(key);
          this.#errors.delete(key);
        }
      },
      (error: unknown) => {
        if (this.#pending.get(key) === result) {
          this.#pending.delete(key);
          this.#errors.set(key, error);
        }
      },
    );
    return result;
  }

  async wait(keys: string[], requireSuccess = true): Promise<void> {
    // An edit may be queued while an earlier one is settling.
    for (;;) {
      const pending = keys
        .map((key) => this.#pending.get(key))
        .filter((value): value is Promise<void> => value !== undefined);
      if (!pending.length) break;
      await Promise.allSettled(pending);
    }
    if (requireSuccess && keys.some((key) => this.#errors.has(key))) {
      throw new Error("An edit has not saved. Correct or retry it before applying.");
    }
  }
}
