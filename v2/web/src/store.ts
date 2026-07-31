import { create } from "zustand";
import { persist } from "zustand/middleware";

type Preferences = {
  playerExpanded: boolean;
  preferredSubtitleLanguage: string;
  setPlayerExpanded(value: boolean): void;
  setPreferredSubtitleLanguage(value: string): void;
};

// Only user preferences belong here. Navigation is in the URL and server data
// belongs in TanStack Query; this prevents stale local state from overriding
// reality after a player, download, or browser restart.
export const usePreferences = create<Preferences>()(persist((set) => ({
  playerExpanded: true,
  preferredSubtitleLanguage: "en",
  setPlayerExpanded: (playerExpanded) => set({ playerExpanded }),
  setPreferredSubtitleLanguage: (preferredSubtitleLanguage) => set({ preferredSubtitleLanguage }),
}), { name: "tv-hub.preferences", version: 1 }));
