import type { PlayerChoice } from './types';

export type PlayerIdentitySelection = {
  keys: string[];
  confirmed: boolean;
};

type PlayerIdentityPickerProps = {
  players: PlayerChoice[];
  value: PlayerIdentitySelection;
  onChange: (value: PlayerIdentitySelection) => void;
  disabled: boolean;
};

export default function PlayerIdentityPicker(props: PlayerIdentityPickerProps) {
  const selected = props.players.filter((player) => props.value.keys.includes(player.key));
  const confirmedNicknames = new Set(['undefinedusername', 'guest']);

  function selectConfirmedNicknames() {
    props.onChange({
      keys: props.players
        .filter((player) => confirmedNicknames.has(player.name.trim().toLowerCase()))
        .map((player) => player.key),
      confirmed: true,
    });
  }

  function toggleIdentity(key: string, checked: boolean) {
    props.onChange({
      keys: checked
        ? [...props.value.keys, key]
        : props.value.keys.filter((selectedKey) => selectedKey !== key),
      confirmed: false,
    });
  }

  return (
    <fieldset className="player-identity-picker" disabled={props.disabled}>
      <legend>选择分析身份 · 可多选</legend>
      <button type="button" className="button button-secondary identity-preset" onClick={selectConfirmedNicknames}>选择默认玩家身份</button>
      <p id="player-identity-help">手动选择要参与同一份报告的玩家身份</p>
      <div className="player-identity-options" aria-describedby="player-identity-help">
        {props.players.map((player) => (
          <label className={`player-identity-option ${props.value.keys.includes(player.key) ? 'is-selected' : ''}`} key={player.key}>
            <input
              type="checkbox"
              checked={props.value.keys.includes(player.key)}
              onChange={(event) => toggleIdentity(player.key, event.target.checked)}
            />
            <span className="player-identity-detail">
              <strong>{player.name}</strong>
              <span className="player-identity-key"><span>player key</span><code>{player.key}</code></span>
              <span className="player-identity-meta">
                {player.user_id !== undefined ? `用户 ID ${player.user_id} · ` : ''}
                {player.identity_source === 'manual' ? '人工归属 · ' : ''}
                回放 {player.replay_count ?? '未保存'} · 谱面 {player.chart_count ?? '未保存'}
              </span>
            </span>
          </label>
        ))}
      </div>
      <div className="player-identity-review">
        <strong role="status">
          已选 {selected.length} / {props.players.length} 个身份
          {selected.length > 1 ? ' · 仅手动合并所选身份' : selected.length === 1 ? ' · 只分析该单一身份' : ''}
        </strong>
        {selected.length ? (
          <>
            <ul>
              {selected.map((player) => <li key={player.key}><b>{player.name}</b><code>{player.key}</code></li>)}
            </ul>
            <label className="player-identity-confirm">
              <input
                type="checkbox"
                checked={props.value.confirmed}
                onChange={(event) => props.onChange({ ...props.value, confirmed: event.target.checked })}
              />
              <span>我已核对上述名称与 player keys，确认仅使用这些身份{selected.length > 1 ? '合并' : ''}分析。更改选择后需重新确认。</span>
            </label>
          </>
        ) : <p>先勾选身份，再核对并确认；不会自动选择任何身份。</p>}
      </div>
    </fieldset>
  );
}
