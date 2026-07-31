import type { EventName, HubEvent } from "./contracts.js";

export class EventHub {
  #next = 1;
  #events: HubEvent[] = [];
  #listeners = new Set<(event: HubEvent) => void>();

  emit(name: EventName, data: unknown): HubEvent {
    const event = { id: this.#next++, name, at: new Date().toISOString(), data };
    this.#events.push(event);
    if (this.#events.length > 200) this.#events.shift();
    for (const listener of this.#listeners) listener(event);
    return event;
  }

  since(id = 0): HubEvent[] { return this.#events.filter((event) => event.id > id); }
  subscribe(listener: (event: HubEvent) => void): () => void { this.#listeners.add(listener); return () => this.#listeners.delete(listener); }
}
