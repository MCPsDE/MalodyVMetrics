import { useEffect, useState } from 'react';

export type Appearance = 'dark' | 'light';
const STORAGE_KEY = 'malodyv-metrics-appearance';
const CHANGE_EVENT = 'malodyv-metrics-appearance-change';

function storedAppearance(): Appearance {
  try { return window.localStorage.getItem(STORAGE_KEY) === 'light' ? 'light' : 'dark'; }
  catch { return 'dark'; }
}

export function currentAppearance(): Appearance {
  return document.documentElement.dataset.theme === 'light' ? 'light' : 'dark';
}

export function initializeAppearance(): void {
  applyAppearance(storedAppearance());
}

export function setAppearance(mode: Appearance): void {
  applyAppearance(mode);
  try { window.localStorage.setItem(STORAGE_KEY, mode); } catch { }
  window.dispatchEvent(new Event(CHANGE_EVENT));
}

function applyAppearance(mode: Appearance): void {
  document.documentElement.dataset.theme = mode;
  document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')
    ?.setAttribute('content', mode === 'light' ? '#e8eff5' : '#101b29');
}

export function useAppearance(): [Appearance, (mode: Appearance) => void] {
  const [mode, setMode] = useState<Appearance>(currentAppearance);
  useEffect(() => {
    const changed = () => setMode(currentAppearance());
    const stored = (event: StorageEvent) => {
      if (event.key !== STORAGE_KEY) return;
      applyAppearance(event.newValue === 'light' ? 'light' : 'dark');
      changed();
    };
    window.addEventListener(CHANGE_EVENT, changed);
    window.addEventListener('storage', stored);
    return () => {
      window.removeEventListener(CHANGE_EVENT, changed);
      window.removeEventListener('storage', stored);
    };
  }, []);
  return [mode, setAppearance];
}
