/** Invalidates asynchronous work when its view or request is superseded. */
export class RequestScope {
  #generation = 0;

  capture(): () => boolean {
    const generation = this.#generation;
    return () => generation === this.#generation;
  }

  begin(): () => boolean {
    this.invalidate();
    return this.capture();
  }

  invalidate(): void {
    this.#generation += 1;
  }
}
