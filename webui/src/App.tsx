import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import './App.css'

type Health = { status: string; version: string }
type OsdTarget = { process_name: string; backend: string; enabled: boolean; label: string }
const get = async <T,>(url: string) => { const response = await fetch(url); if (!response.ok) throw Error(); return response.json() as Promise<T> }

export default function App() {
  const [health, setHealth] = useState<Health | null>(null)
  const [targets, setTargets] = useState<OsdTarget[]>([])
  const [note, setNote] = useState('正在请求本地 API。')
  const [form, setForm] = useState<OsdTarget>({ process_name: 'msedge.exe', backend: 'd3d11', enabled: false, label: 'Browser OSD simulation' })
  const refresh = async () => { try { const [service, osd] = await Promise.all([get<Health>('/api/health'), get<{ targets: OsdTarget[] }>('/api/osd/targets')]); setHealth(service); setTargets(osd.targets); setNote('本地状态和 OSD 白名单已同步。') } catch { setHealth(null); setNote('无法读取本地 API；请确认 FastAPI 服务仍在运行。') } }
  useEffect(() => { void refresh() }, [])
  const save = async (event: FormEvent) => { event.preventDefault(); try { const response = await fetch('/api/osd/targets', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(form) }); if (!response.ok) throw Error(); await refresh(); setNote(`已保存 ${form.process_name}；这是 OSD 后端的计划白名单，当前尚未注入。`) } catch { setNote('保存失败：进程名须为 .exe，且必须选择已支持的图形后端。') } }
  return <main className="shell"><aside><div className="brand"><b>GS</b><span>LOCAL AUTOMATION<strong>GameSight</strong></span></div><nav><a className="active" href="#overview">01 总览</a><a href="#osd">02 OSD 白名单</a></nav><p className={health ? 'online' : ''}>● {health ? '本地服务已连接' : '本地服务不可用'}</p></aside><section className="workspace"><header><div><small>CONTROL ROOM / {health ? `v${health.version}` : '—'}</small><h1>Automation,<br />kept observable.</h1></div><button onClick={() => void refresh()}>刷新状态</button></header><div className="intro" id="overview"><small>系统状态</small><h2>浏览器 OSD 模拟已准备</h2><p>先登记浏览器进程，验证选择与附着流程；不扫描或自动对未知进程启用。原生 DX 注入后端尚未实现。</p></div><section className="osd" id="osd"><div><small>EXPLICIT TARGETS ONLY</small><h2>OSD 白名单</h2><p>用户填写进程名与图形后端。浏览器通常经 ANGLE 使用 D3D11，可作为第一项模拟目标。</p></div><form onSubmit={save}><label>进程名<input value={form.process_name} onChange={event => setForm({ ...form, process_name: event.target.value })} /></label><label>图形后端<select value={form.backend} onChange={event => setForm({ ...form, backend: event.target.value })}><option value="d3d11">D3D11</option><option value="d3d12">D3D12</option><option value="opengl">OpenGL</option><option value="vulkan">Vulkan</option></select></label><label>备注<input value={form.label} onChange={event => setForm({ ...form, label: event.target.value })} /></label><label className="toggle"><input type="checkbox" checked={form.enabled} onChange={event => setForm({ ...form, enabled: event.target.checked })} />标记为计划启用</label><button type="submit">保存白名单项</button></form><div className="target-list">{targets.length ? targets.map(target => <p key={target.process_name}><code>{target.process_name}</code> <span>{target.backend.toUpperCase()}</span> {target.enabled ? '计划启用' : '仅登记'} — {target.label || '未备注'}</p>) : <p>尚未登记目标。</p>}</div></section><div className="activity"><small>LOCAL EVENT</small><h3>连接记录</h3><p>{new Date().toLocaleTimeString('zh-CN')}　—　{note}</p></div></section></main>
}
