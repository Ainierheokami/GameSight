import { useEffect, useRef, useState, type ReactNode } from "react";
import type { Loaded } from "./http";
import { SCRIPT_GROUPS, groupByGame, scriptGroup, type LinkedGame, type Links, type ScreenRule } from "./relationGraph";
import type { ScreensByGame } from "./useScreens";
import "./Relations.css";

type ListScript = { id: string; game_id: string; name: string; scope: "global" | "game"; enabled: boolean; steps: unknown[] };
type ListTask = Omit<ListScript, "steps"> & { scripts: unknown[] };
type AssetLike = { path: string; name: string; url: string; category?: string };

function ListItem({
  item,
  detail,
  selected,
  copyLabel,
  onSelect,
  onCopy,
}: {
  item: { id: string; name: string; enabled: boolean };
  detail: string;
  selected: boolean;
  copyLabel: string;
  onSelect: () => void;
  onCopy: () => void;
}) {
  return (
    <div className={`list-item-wrapper ${selected ? "selected" : ""}`}>
      <button type="button" className="list-item-main" aria-current={selected || undefined} onClick={onSelect}>
        <b>{item.name || item.id}</b>
        <small>{item.enabled ? detail : `已停用 · ${detail}`}</small>
      </button>
      <button type="button" className="list-item-copy-btn" title={copyLabel} aria-label={`${copyLabel}：${item.name}`} onClick={onCopy}>
        📋
      </button>
    </div>
  );
}

export function ScriptList<T extends ListScript>({
  games,
  scripts,
  links,
  selectedId,
  onSelect,
  onCopy,
}: {
  games: LinkedGame[];
  scripts: T[];
  links: Links;
  selectedId: string;
  onSelect: (script: T) => void;
  onCopy: (script: T) => void;
}) {
  const [opened, setOpened] = useState<Record<string, boolean>>({});
  const groups = groupByGame(games, scripts);
  const current = groups.find((game) => game.items.some((item) => item.id === selectedId)) ?? groups[0];
  return (
    <>
      {groups.map((game) => {
        const gameOpen = opened[game.id] ?? game === current;
        return (
        <section className="grouped-list" key={game.id} aria-label={`${game.name}的脚本`}>
          <button type="button" className="grouped-game" aria-expanded={gameOpen} onClick={() => setOpened({ ...opened, [game.id]: !gameOpen })}>
            <span aria-hidden="true">{gameOpen ? "▾" : "▸"}</span> {game.name}
            <small>{game.items.length}</small>
          </button>
          {gameOpen && SCRIPT_GROUPS.map((group) => {
            const items = game.items.filter((item) => scriptGroup(links.scripts.get(item.id)) === group.id);
            if (!items.length) return null;
            const key = `${game.id}/${group.id}`;
            const open = opened[key] ?? (group.id !== "helper" || items.some((item) => item.id === selectedId));
            return (
              <div key={group.id}>
                <button
                  type="button"
                  className="grouped-toggle"
                  aria-expanded={open}
                  title={group.hint}
                  onClick={() => setOpened({ ...opened, [key]: !open })}
                >
                  <span aria-hidden="true">{open ? "▾" : "▸"}</span>
                  <b>{group.label}</b> {items.length}
                  <small>{group.hint}</small>
                </button>
                {open &&
                  items.map((item) => (
                    <ListItem
                      key={item.id}
                      item={item}
                      detail={`${item.steps.length} 个步骤`}
                      selected={item.id === selectedId}
                      copyLabel="复制此脚本为草稿"
                      onSelect={() => onSelect(item)}
                      onCopy={() => onCopy(item)}
                    />
                  ))}
              </div>
            );
          })}
        </section>
        );
      })}
    </>
  );
}

export function TaskList<T extends ListTask>({
  games,
  tasks,
  selectedId,
  onSelect,
  onCopy,
}: {
  games: LinkedGame[];
  tasks: T[];
  selectedId: string;
  onSelect: (task: T) => void;
  onCopy: (task: T) => void;
}) {
  return (
    <>
      {groupByGame(games, tasks).map((game) => (
        <section className="grouped-list" key={game.id} aria-label={`${game.name}的任务`}>
          <h3>{game.name}</h3>
          {game.items.map((item) => (
            <ListItem
              key={item.id}
              item={item}
              detail={`${item.scripts.length} 个脚本`}
              selected={item.id === selectedId}
              copyLabel="复制此任务为草稿"
              onSelect={() => onSelect(item)}
              onCopy={() => onCopy(item)}
            />
          ))}
        </section>
      ))}
    </>
  );
}

function Row({ label, empty, children }: { label: string; empty: string; children: ReactNode[] }) {
  return (
    <>
      <dt>{label}</dt>
      <dd>{children.length ? children : <span className="relation-none">{empty}</span>}</dd>
    </>
  );
}

/** 脚本页：这个脚本被谁用、又用了什么。按已保存的内容算。 */
export function ScriptRelations({
  scriptId,
  gameId,
  links,
  assets,
  screens,
  onOpenTask,
  onOpenScript,
  onOpenAsset,
}: {
  scriptId: string;
  gameId: string;
  links: Links;
  assets: AssetLike[];
  screens: ScreensByGame;
  onOpenTask: (id: string) => void;
  onOpenScript: (id: string) => void;
  onOpenAsset: (path: string) => void;
}) {
  const own = links.scripts.get(scriptId);
  if (!own) return null;
  const rules = screens[gameId]?.state === "ready" ? screens[gameId].data : [];
  return (
    <section className="relation-panel" aria-label="和其他内容的关系">
      <dl>
        <Row label="谁在用它" empty="没有任务或脚本用它，需要时单独运行">
          {[
            ...own.tasks.map((task) => (
              <button type="button" className="relation-chip" key={`t-${task.id}`} onClick={() => onOpenTask(task.id)}>
                任务「{task.name}」{task.enabled ? "" : "（在里面被跳过）"}
              </button>
            )),
            ...own.callers.map((caller) => (
              <button type="button" className="relation-chip" key={`s-${caller.id}`} onClick={() => onOpenScript(caller.id)}>
                脚本「{caller.name}」
              </button>
            )),
            ...own.autoUses.map((use) => (
              <span className="relation-chip static" key={`a-${use}`}>系统：{use}</span>
            )),
          ]}
        </Row>
        <Row label="它会调用" empty="不调用别的脚本">
          {own.calls.map((called) => (
            <button type="button" className="relation-chip" key={called.id} onClick={() => onOpenScript(called.id)}>
              脚本「{called.name}」
            </button>
          ))}
        </Row>
        <Row label="靠什么认路" empty="没有直接用到素材或画面规则">
          {[
            ...own.assets.map((path) => {
              const asset = assets.find((item) => item.path === path);
              return (
                <button type="button" className="relation-chip" key={path} onClick={() => onOpenAsset(path)}>
                  {asset && <img src={asset.url} alt="" />}素材「{asset?.name ?? path.replace("asset://", "")}」
                </button>
              );
            }),
            ...own.screens.map((id) => (
              <button type="button" className="relation-chip" key={`screen-${id}`} onClick={() => onOpenAsset("")}>
                画面「{rules.find((rule) => rule.id === id)?.name ?? id}」
              </button>
            )),
          ]}
        </Row>
      </dl>
    </section>
  );
}

const SCREEN_KINDS: Record<ScreenRule["kind"], string> = {
  page: "普通画面",
  popup: "弹窗，挡路时自动关掉",
  wait: "等它自己过去",
  stop: "停下来等人处理",
};

export function ScreenRules({
  gameName,
  screens,
  links,
  scriptNames,
  onOpenScript,
}: {
  gameName: string;
  screens: Loaded<ScreenRule[]> | undefined;
  links: Links;
  scriptNames: Map<string, string>;
  onOpenScript: (id: string) => void;
}) {
  const usersOf = (screenId: string) =>
    [...links.scripts].filter(([id, own]) => own.screens.includes(screenId) && scriptNames.has(id)).map(([id]) => ({ id, name: scriptNames.get(id)! }));
  const rules = screens?.state === "ready" ? screens.data : [];
  return (
    <section className="tool-card screen-rules">
      <h2>画面规则</h2>
      <p>脚本靠画面上的文字认出自己停在哪，再决定怎么走。从上到下匹配，先对上的算数。</p>
      {(!screens || screens.state === "loading") && <p role="status">正在读取画面规则…</p>}
      {screens?.state === "outdated" && <p className="relation-problem">后端还没更新，看不了画面规则；脚本照常使用。</p>}
      {screens?.state === "failed" && <p className="relation-problem" role="alert">画面规则没读到：{screens.message}</p>}
      {screens?.state === "ready" && !rules.length && (
        <p>{gameName}还没有画面规则，脚本只靠素材和文字找位置。需要时在这个游戏的工作区目录里加 screens.json。</p>
      )}
      {!!rules.length && (
        <table>
          <thead>
            <tr><th>画面</th><th>看到这些文字就认定</th><th>遇到时</th><th>谁会回到这里</th></tr>
          </thead>
          <tbody>
            {rules.map((rule) => {
              const users = usersOf(rule.id);
              return (
                <tr key={rule.id}>
                  <th scope="row">{rule.name}</th>
                  <td>{rule.texts.map((text) => text.split("|").map((word) => `「${word}」`).join("或")).join("，并且有") || "没写"}</td>
                  <td title={rule.reason || undefined}>
                    {SCREEN_KINDS[rule.kind] ?? rule.kind}
                    {rule.forbidden && <b className="screen-forbidden">助手不能在这里点</b>}
                  </td>
                  <td>
                    {users.length
                      ? users.map((user) => (
                          <button type="button" className="relation-chip" key={user.id} onClick={() => onOpenScript(user.id)}>{user.name}</button>
                        ))
                      : "—"}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </section>
  );
}

/** 素材卡片上的「谁在用」。focused 时滚到眼前并标出来。 */
export function AssetUsage({
  asset,
  links,
  combatUsers,
  focused,
  onOpenScript,
}: {
  asset: AssetLike;
  links: Links;
  combatUsers: string[];
  focused: boolean;
  onOpenScript: (id: string) => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (focused) ref.current?.scrollIntoView({ block: "center" });
  }, [focused]);
  const users = links.assetUsers.get(asset.path) ?? [];
  return (
    <div className={`asset-usage ${focused ? "focused" : ""}`} ref={ref}>
      {users.map((user) => (
        <button type="button" className="relation-chip" key={user.id} title={`打开脚本「${user.name}」`} onClick={() => onOpenScript(user.id)}>
          {user.name}
        </button>
      ))}
      {combatUsers.map((name) => <span key={name}>配队「{name}」</span>)}
      {!users.length && !combatUsers.length && <span>{asset.category === "character" ? "识别人物时用" : "没有脚本直接用它"}</span>}
    </div>
  );
}
