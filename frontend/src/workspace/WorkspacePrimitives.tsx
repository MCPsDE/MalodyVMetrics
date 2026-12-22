import type { ReactNode } from 'react';
import { AlertCircle } from 'lucide-react';

export function ControlGroup({ label, children }: { label: string; children: ReactNode }) {
  return <fieldset className="control-group"><legend>{label}</legend><div>{children}</div></fieldset>;
}

export function ChoiceButton({ active, onClick, children }: { active: boolean; onClick: () => void; children: ReactNode }) {
  return <button className={`choice-button ${active ? 'active' : ''}`} aria-pressed={active} onClick={onClick} type="button">{children}</button>;
}

export function InlineError({ children }: { children: ReactNode }) {
  return <div className="inline-error" role="alert"><AlertCircle size={18} /><span>{children}</span></div>;
}
