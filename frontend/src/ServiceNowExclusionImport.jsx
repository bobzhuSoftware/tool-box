import { useEffect, useState } from 'react'

const nameKey = (s) => s.trim().replace(/\s+/g, ' ').toLowerCase()
const TABS = [
  { id: 'matched', label: '同一客户' },
  { id: 'added', label: '新增' },
  { id: 'removed', label: '删除' },
]

// Paste a new customer list, see how it differs from the current one (same customer under another name /
// only new / only current), untick what should not change, then apply and save.
export default function ServiceNowExclusionImport({ store, currentEntries, onClose, onApplied }) {
  const { saving, save, api } = store
  const [text, setText] = useState('')
  const [diff, setDiff] = useState(null)
  const [pick, setPick] = useState({ matched: [], added: [], removed: [] })
  const [tab, setTab] = useState('matched')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  const compare = async () => {
    setBusy(true)
    setError('')
    const res = await api('/api/servicenow/exclusions/import', 'POST', { entries: currentEntries, text })
    setBusy(false)
    if (!res.ok) {
      setError(res.error || '对比失败')
      return
    }
    setDiff(res.data)
    setPick({
      matched: res.data.matched.map(() => true),
      added: res.data.added.map(() => true),
      removed: res.data.removed.map(() => true),
    })
    setTab(res.data.matched.length ? 'matched' : res.data.added.length ? 'added' : 'removed')
  }

  const toggle = (group, i) => setPick((p) => ({ ...p, [group]: p[group].map((v, j) => (j === i ? !v : v)) }))
  const setAll = (group, value) => setPick((p) => ({ ...p, [group]: p[group].map(() => value) }))
  const count = (group) => pick[group].filter(Boolean).length

  const apply = async () => {
    const merged = new Map()
    const separate = []
    diff.matched.forEach((m, i) => {
      if (pick.matched[i]) merged.set(nameKey(m.current), m.entry)
      else separate.push(m.new_entry)
    })
    const dropped = new Set(diff.removed.filter((_, i) => pick.removed[i]).map((r) => nameKey(r.name)))
    const out = []
    for (const e of currentEntries) {
      const key = nameKey(e.name)
      if (merged.has(key)) out.push(merged.get(key))
      else if (!dropped.has(key)) out.push(e)
    }
    out.push(...separate, ...diff.added.filter((_, i) => pick.added[i]).map((a) => a.entry))
    const res = await save({ entries: out, previous_entries: currentEntries })
    if (res.ok) onApplied()
    else setError(res.error || '保存失败')
  }

  const rows = diff ? diff[tab] : []
  const header = (group, label) => (
    <th>
      <input
        type="checkbox"
        title="全选/全不选"
        checked={pick[group].length > 0 && count(group) === pick[group].length}
        onChange={(e) => setAll(group, e.target.checked)}
      />{' '}{label}
    </th>
  )

  return (
    <div className="sn-modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose() }}>
      <div className="sn-modal sn-modal-xl" role="dialog" aria-modal="true" aria-label="导入新名单">
        <div className="sn-modal-title">导入新名单并对比</div>
        <p className="sn-hint">
          粘贴新的客户名单，一行一个；可以带类别（名字后面跟 Tab 或空格再加 flagship / focus / strategic，从 Excel 复制两列即可）。
          同一客户的不同写法（如 Google 和 Alphabet (Google)）会配成一对，只把真正新增和真正消失的列出来。
        </p>
        <textarea
          className="sn-ex-import-text"
          rows={diff ? 3 : 8}
          value={text}
          placeholder={'Alphabet (Google)\tfocus\nHPI/HPE\tstrategic'}
          onChange={(e) => { setText(e.target.value); setDiff(null) }}
          spellCheck={false}
        />
        <div className="sn-links-form-actions">
          <button className="btn-outline btn-sm" onClick={compare} disabled={busy || !text.trim()}>
            {busy ? '对比中…' : '对比'}
          </button>
          {error && <span className="sn-links-error">{error}</span>}
        </div>

        {diff && (
          <>
            <div className="sn-tabs">
              {TABS.map((t) => (
                <button key={t.id} className={`sn-tab ${tab === t.id ? 'active' : ''}`} onClick={() => setTab(t.id)}>
                  {t.label} ({diff[t.id].length})
                </button>
              ))}
            </div>
            {tab === 'removed' && diff.removed.length > 0 && (
              <p className="sn-mig-warn">这些客户不在新名单里，勾选的会被删除。请确认它们真的不需要了。</p>
            )}
            {rows.length === 0 ? (
              <p className="sn-links-empty">没有。</p>
            ) : (
              <div className="sn-ex-scroll">
                <table className="sn-ex-table">
                  {tab === 'matched' && (
                    <>
                      <thead><tr>{header('matched', '合并')}<th>当前名单</th><th></th><th>新名单</th><th>配对依据</th><th>合并后的别名</th></tr></thead>
                      <tbody>
                        {diff.matched.map((m, i) => (
                          <tr key={i} className={pick.matched[i] && m.changed ? 'sn-ex-changed' : ''}>
                            <td><input type="checkbox" checked={pick.matched[i] || false} onChange={() => toggle('matched', i)} /></td>
                            <td>{m.current}</td>
                            <td>→</td>
                            <td>{m.new}{m.entry.category ? ` · ${m.entry.category}` : ''}</td>
                            <td>{m.reason}</td>
                            <td>{m.entry.aliases.join('、') || '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </>
                  )}
                  {tab === 'added' && (
                    <>
                      <thead><tr>{header('added', '添加')}<th>名字</th><th>类别</th></tr></thead>
                      <tbody>
                        {diff.added.map((a, i) => (
                          <tr key={i}>
                            <td><input type="checkbox" checked={pick.added[i] || false} onChange={() => toggle('added', i)} /></td>
                            <td>{a.name}</td>
                            <td>{a.category || '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </>
                  )}
                  {tab === 'removed' && (
                    <>
                      <thead><tr>{header('removed', '删除')}<th>名字</th><th>类别</th></tr></thead>
                      <tbody>
                        {diff.removed.map((r, i) => (
                          <tr key={i}>
                            <td><input type="checkbox" checked={pick.removed[i] || false} onChange={() => toggle('removed', i)} /></td>
                            <td>{r.name}</td>
                            <td>{r.category || '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </>
                  )}
                </table>
              </div>
            )}
            <p className="sn-hint">
              旧写法会保留为别名；保存后可以在名单工具栏用「撤销上次导入」恢复。不想合并的配对，取消勾选即可当作两个不同的客户。
            </p>
          </>
        )}

        <div className="sn-links-form-actions">
          {diff && (
            <button className="btn-primary sn-btn" onClick={apply} disabled={saving}>
              {saving ? '保存中…' : `应用并保存（合并 ${count('matched')}，添加 ${count('added')}，删除 ${count('removed')}）`}
            </button>
          )}
          <button className="btn-outline btn-sm" onClick={onClose}>关闭</button>
        </div>
      </div>
    </div>
  )
}
