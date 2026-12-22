import { Moon, Sun } from 'lucide-react';
import { useAppearance } from './appearance';

export default function AppearanceToggle() {
  const [mode, setMode] = useAppearance();
  return <div className="appearance-switch" role="group" aria-label="界面主题">
    <button type="button" aria-label="暗色主题" aria-pressed={mode === 'dark'} className={mode === 'dark' ? 'active' : ''} onClick={() => setMode('dark')}><Moon size={17} /><span>暗色</span></button>
    <button type="button" aria-label="亮色主题" aria-pressed={mode === 'light'} className={mode === 'light' ? 'active' : ''} onClick={() => setMode('light')}><Sun size={17} /><span>亮色</span></button>
  </div>;
}
