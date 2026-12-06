import { useEffect, useMemo, useRef, useState } from 'react'
import ServiceNowExclusionImport from './ServiceNowExclusionImport'
import { confidenceLabel } from './serviceNowUtils'

const CATEGORIES = ['flagship', 'focus', 'strategic']
const SAMPLE_HINT = 'EDIC0010363_LENOVO_EDI Adjustment_Air & Sea IT_APAC\nEDIC0010381_INFINEON - TECHNOLOGIES_EDI Adjustment_Air & Sea IT_AMER'

let keySeq = 0
const withKey = (e) => ({ key: ++keySeq, name: e.name, aliases: [...(e.aliases || [])], category: e.category || '' })
const plain = ({ name, aliases, category }) => ({ name, aliases, category })
const norm = (s) => s.toLowerCase().replace(/&/g, ' and ').replace(/[^\p{L}\p{N}]+/gu, ' ').trim()
const toText = (rows) =>
  rows
    .filter((r) => r.name.trim())
    .map((r) => [r.name.trim(), ...r.aliases, ...(r.category ? [`@${r.category}`] : [])].join(' | '))
    .join('\n')

// Adds aliases on Enter / comma / leaving the box; "a, b" adds two.
function AliasAdder({ onAdd }) {
  const [value, setValue] = useState('')
  const commit = () => {
    const parts = value.split(/[,;\n]/).map((s) => s.trim()).filter(Boolean)
    if (parts.length) onAdd(parts)
    setValue('')
  }
  return (
    <input
      className="sn-ex-alias-input"
      value={value}
      placeholder="＋ 别名"
      onChange={(e) => setValue(e.target.value)}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ',') {
          e.preventDefault()
          commit()
        }
      }}
      onBlur={commit}
    />
  )
}

// The per-user customer list as a table (category, name, aliases), with search, import, a text mode for bulk
// editing and a box to try it on pasted short descriptions. Edits are held until saved.
export default function ServiceNowExclusions({ store }) {
  const { config, loaded, error, saving, save, api } = store
  const [open, setOpen] = useState(false)
  const [rows, setRows] = useState([])
  const [analysis, setAnalysis] = useState({}) // row key -> { auto_aliases, warnings }
  const [changed, setChanged] = useState(() => new Set())
  const [dirty, setDirty] = useState(false)
  const [removed, setRemoved] = useState(0)
  const [focusKey, setFocusKey] = useState(null)
  const [search, setSearch] = useState('')
  const [catFilter, setCatFilter] = useState('')
  const [textMode, setTextMode] = useState(false)
  const [text, setText] = useState('')
  const [textError, setTextError] = useState('')
  const [importing, setImporting] = useState(false)
  const [samples, setSamples] = useState('')
  const [results, setResults] = useState(null)
  const [testError, setTestError] = useState('')
  const previewSeq = useRef(0)
  const testSeq = useRef(0)

  // The saved list is the draft until the user edits something.
  useEffect(() => {
    if (dirty) return
    const next = config.entries.map(withKey)
    setRows(next)
    setAnalysis(Object.fromEntries(next.map((r, i) => [r.key, config.analysis?.[i]])))
    setChanged(new Set())
    setRemoved(0)
  }, [config.entries, config.analysis, dirty])

  const filled = useMemo(() => rows.filter((r) => r.name.trim()), [rows])

  // Derived aliases and warnings of the edited list.
  useEffect(() => {
    if (!dirty || !open) return undefined
    const seq = ++previewSeq.current
    const sent = rows
    const timer = setTimeout(async () => {
      const res = await api('/api/servicenow/exclusions/preview', 'POST', { entries: sent.map(plain) })
      if (res.ok && seq === previewSeq.current) {
        setAnalysis(Object.fromEntries(sent.map((r, i) => [r.key, res.data[i]])))
      }
    }, 400)
    return () => clearTimeout(timer)
  }, [rows, dirty, open]) // eslint-disable-line react-hooks/exhaustive-deps

  // Live try-out of the pasted short descriptions against the edited list.
  useEffect(() => {
    if (!open || !samples.trim()) {
      setResults(null)
      return undefined
    }
    const seq = ++testSeq.current
    const timer = setTimeout(async () => {
      const res = await api('/api/servicenow/exclusions/test', 'POST', { entries: filled.map(plain), samples: samples.split('\n') })
      if (seq !== testSeq.current) return
      if (res.ok) {
        setResults(res.data)
        setTestError('')
      } else setTestError(res.error || '测试失败')
    }, 400)
    return () => clearTimeout(timer)
  }, [samples, rows, open]) // eslint-disable-line react-hooks/exhaustive-deps

  const edit = (key, patch) => {
    setRows((rs) => rs.map((r) => (r.key === key ? { ...r, ...patch } : r)))
    setChanged((c) => new Set(c).add(key))
    setDirty(true)
  }

  const addAliases = (row, names) => {
    const known = new Set([norm(row.name), ...row.aliases.map(norm)])
    const fresh = names.filter((n) => !known.has(norm(n)) && known.add(norm(n)))
    if (fresh.length) edit(row.key, { aliases: [...row.aliases, ...fresh] })
  }

  const addRow = () => {
    const row = withKey({ name: '', aliases: [], category: 'strategic' })
    setRows((rs) => [row, ...rs])
    setChanged((c) => new Set(c).add(row.key))
    setDirty(true)
    setSearch('')
    setCatFilter('')
    setFocusKey(row.key)
  }

  const remove = (key) => {
    setRows((rs) => rs.filter((r) => r.key !== key))
    setRemoved((n) => n + 1)
    setDirty(true)
  }

  const saveRows = async () => {
    const res = await save({ entries: filled.map(plain) })
    if (res.ok) setDirty(false)
  }

  const undoImport = async () => {
    if (dirty && !window.confirm('撤销会放弃当前未保存的修改，继续？')) return
    const res = await save({ entries: config.previous_entries, previous_entries: [] })
    if (res.ok) setDirty(false)
  }

  const enterTextMode = () => {
    setText(toText(rows))
    setTextError('')
    setTextMode(true)
  }

  const applyText = async () => {
    const res = await api('/api/servicenow/exclusions/parse', 'POST', { text })
    if (!res.ok) {
      setTextError(res.error || '解析失败')
      return
    }
    const next = res.data.map(withKey)
    setRows(next)
    setChanged(new Set(next.map((r) => r.key)))
    setDirty(true)
    setTextMode(false)
  }

  const counts = CATEGORIES.map((c) => [c, rows.filter((r) => r.category === c).length])
  const needle = search.trim().toLowerCase()
  const visible = rows.filter((r) => {
    if (catFilter && r.category !== catFilter) return false
    if (!needle) return true
    const auto = (analysis[r.key]?.auto_aliases || []).map((a) => a.text)
    return [r.name, ...r.aliases, ...auto].some((s) => s.toLowerCase().includes(needle))
  })

  return (
    <div className="sn-ex">
      <button className="sn-links-toggle" onClick={() => setOpen(!open)} aria-expanded={open}>
        <span className="sn-links-caret">{open ? '▾' : '▸'}</span>
        🚫 排除客户{loaded ? ` (${config.entries.length}${config.enabled ? '' : '，已停用'})` : ''}
      </button>
      {open && (
        <div className="sn-ex-panel">
          {error && <p className="sn-links-error" role="alert">{error}</p>}
          <label className="sn-ex-enable">
            <input
              type="checkbox"
              checked={config.enabled}
              disabled={!loaded || saving}
              onChange={(e) => save({ enabled: e.target.checked })}
            />
            统计时排除这些客户的 ticket（下次刷新生效）
          </label>
          <details className="sn-ex-help">
            <summary>ⓘ 怎么匹配</summary>
            <p className="sn-hint">
              客户取 short description 以 _ 分隔的第二段，与这里的客户名和别名比对（不区分大小写和标点）。
              灰色别名是系统自动生成的：括号内外、/ 两侧、去掉 Corp./Inc. 等后缀的写法和缩写。
            </p>
            <ul className="sn-hint">
              <li><strong>命中</strong>名字或别名 = 排除。4 个字符以内的名字（如 HP、Dell）要求是独立的词，避免误伤 Pacer 这类。</li>
              <li><strong>待复核</strong>：多词名字的词都在但顺序不同，或拼写相近（如 Ericsoon）= 也排除，在复核里标出来。</li>
              <li><strong>疑似</strong>：多词名字只共有一个词（如 Western Union 对 Western Digital）= 不排除，只在复核里提示。</li>
            </ul>
          </details>

          {textMode ? (
            <div className="sn-ex-textmode">
              <span className="sn-hint">
                一行一个客户：<code>名字 | 别名 | 别名 | @flagship</code>（别名和类别可省略）。也可以直接粘贴 Excel 的两列（名字 + 类别）。
              </span>
              <textarea
                className="sn-ex-terms"
                rows={14}
                value={text}
                onChange={(e) => setText(e.target.value)}
                spellCheck={false}
              />
              <div className="sn-links-form-actions">
                <button className="btn-primary sn-btn" onClick={applyText}>应用到表格</button>
                <button className="btn-outline btn-sm" onClick={() => setTextMode(false)}>取消</button>
                {textError && <span className="sn-links-error">{textError}</span>}
              </div>
            </div>
          ) : (
            <>
              <div className="sn-ex-toolbar">
                <div className="sn-ex-chips">
                  <button className={`sn-ex-chip ${catFilter === '' ? 'active' : ''}`} onClick={() => setCatFilter('')}>
                    全部 {rows.length}
                  </button>
                  {counts.map(([c, n]) => (
                    <button
                      key={c}
                      className={`sn-ex-chip sn-ex-cat-${c} ${catFilter === c ? 'active' : ''}`}
                      onClick={() => setCatFilter(catFilter === c ? '' : c)}
                    >
                      {c} {n}
                    </button>
                  ))}
                </div>
                <input
                  className="sn-ex-search"
                  type="search"
                  value={search}
                  placeholder="🔍 搜索名字或别名"
                  onChange={(e) => setSearch(e.target.value)}
                />
                <button className="btn-outline btn-sm" onClick={addRow} disabled={!loaded}>＋ 添加客户</button>
                <button className="btn-outline btn-sm" onClick={() => setImporting(true)} disabled={!loaded}>⇪ 导入新名单</button>
                <button className="btn-outline btn-sm" onClick={enterTextMode} disabled={!loaded}>📝 文本模式</button>
                {config.previous_entries?.length > 0 && (
                  <button className="btn-outline btn-sm" onClick={undoImport} disabled={saving}>
                    ↶ 撤销上次导入
                  </button>
                )}
              </div>

              <div className="sn-ex-scroll">
                <table className="sn-ex-table sn-ex-list">
                  <thead>
                    <tr><th>类别</th><th>客户名</th><th>别名（灰色为自动生成）</th><th></th></tr>
                  </thead>
                  <tbody>
                    {visible.map((r) => {
                      const info = analysis[r.key]
                      return (
                        <tr key={r.key} className={changed.has(r.key) ? 'sn-ex-changed' : ''}>
                          <td>
                            <select
                              className={`sn-ex-cat sn-ex-cat-${r.category || 'none'}`}
                              value={r.category}
                              onChange={(e) => edit(r.key, { category: e.target.value })}
                            >
                              {CATEGORIES.map((c) => <option key={c} value={c}>{c}</option>)}
                              <option value="">（无）</option>
                            </select>
                          </td>
                          <td>
                            <input
                              className="sn-ex-name"
                              value={r.name}
                              placeholder="客户名"
                              autoFocus={focusKey === r.key}
                              onChange={(e) => edit(r.key, { name: e.target.value })}
                            />
                            {info?.warnings?.map((w) => <div key={w} className="sn-ex-warn">⚠ {w}</div>)}
                          </td>
                          <td>
                            <div className="sn-ex-aliases">
                              {r.aliases.map((a) => (
                                <span key={a} className="sn-ex-alias">
                                  {a}
                                  <button
                                    title="删除这个别名"
                                    onClick={() => edit(r.key, { aliases: r.aliases.filter((x) => x !== a) })}
                                  >×</button>
                                </span>
                              ))}
                              {(info?.auto_aliases || []).map((a) => (
                                <span key={a.text} className="sn-ex-alias sn-ex-alias-auto" title={`自动：${a.why}`}>{a.text}</span>
                              ))}
                              <AliasAdder onAdd={(names) => addAliases(r, names)} />
                            </div>
                          </td>
                          <td>
                            <button className="sn-ex-del" title="删除这个客户" onClick={() => remove(r.key)}>🗑</button>
                          </td>
                        </tr>
                      )
                    })}
                    {visible.length === 0 && (
                      <tr><td colSpan={4} className="sn-links-empty">{rows.length ? '没有符合条件的客户。' : '名单是空的，点「＋ 添加客户」或「⇪ 导入新名单」。'}</td></tr>
                    )}
                  </tbody>
                </table>
              </div>

              {dirty && (
                <div className="sn-ex-savebar">
                  <span>有未保存的修改（改动 {changed.size} 行{removed ? `，删除 ${removed} 行` : ''}）</span>
                  <button className="btn-primary sn-btn" onClick={saveRows} disabled={saving}>
                    {saving ? '保存中…' : '保存'}
                  </button>
                  <button className="btn-outline btn-sm" onClick={() => setDirty(false)} disabled={saving}>放弃修改</button>
                </div>
              )}
            </>
          )}

          <details className="sn-ex-test">
            <summary><strong>试一试</strong></summary>
            <span className="sn-hint">粘贴几条 short description（一行一条），按上面表格里的名单（未保存也行）实时看会不会被排除，不需要连接 ServiceNow。</span>
            <textarea
              rows={4}
              value={samples}
              placeholder={SAMPLE_HINT}
              onChange={(e) => setSamples(e.target.value)}
              spellCheck={false}
            />
            {testError && <span className="sn-links-error">{testError}</span>}
            {results && (
              <table className="sn-ex-table">
                <thead>
                  <tr><th>Short description</th><th>客户（第二段）</th><th>结果</th></tr>
                </thead>
                <tbody>
                  {results.map((r, i) => (
                    <tr key={i} className={r.excluded ? 'sn-ex-changed' : ''}>
                      <td>{r.short_description}</td>
                      <td>{r.customer ?? '（没有第二段）'}</td>
                      <td>
                        {r.excluded
                          ? `排除（命中 ${r.matched}${confidenceLabel(r)}：${r.reason}）`
                          : r.matched ? `保留（${confidenceLabel(r, true)}${r.matched}：${r.reason}）` : '保留'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </details>
        </div>
      )}
      {importing && (
        <ServiceNowExclusionImport
          store={store}
          currentEntries={filled.map(plain)}
          onClose={() => setImporting(false)}
          onApplied={() => { setImporting(false); setDirty(false) }}
        />
      )}
    </div>
  )
}
