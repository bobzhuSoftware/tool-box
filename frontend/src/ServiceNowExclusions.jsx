import { useEffect, useState } from 'react'

const SAMPLE_HINT = 'EDIC0010363_LENOVO_EDI Adjustment_Air & Sea IT_APAC\nEDIC0010381_INFINEON - TECHNOLOGIES_EDI Adjustment_Air & Sea IT_AMER'

// The per-user customer exclusion list, with a box to try it on pasted short descriptions.
export default function ServiceNowExclusions({ store }) {
  const { config, loaded, error, saving, save, api } = store
  const [open, setOpen] = useState(false)
  const [draft, setDraft] = useState('')
  const [dirty, setDirty] = useState(false)
  const [samples, setSamples] = useState('')
  const [results, setResults] = useState(null)
  const [testing, setTesting] = useState(false)
  const [testError, setTestError] = useState('')

  useEffect(() => {
    if (!dirty) setDraft(config.terms.join('\n'))
  }, [config.terms, dirty])

  const draftTerms = () => draft.split('\n').map((t) => t.trim()).filter(Boolean)

  const saveTerms = async () => {
    const res = await save({ terms: draftTerms() })
    if (res.ok) setDirty(false)
  }

  const test = async () => {
    setTesting(true)
    setTestError('')
    const res = await api('/api/servicenow/exclusions/test', 'POST', {
      terms: draftTerms(),
      samples: samples.split('\n'),
    })
    setTesting(false)
    if (res.ok) setResults(res.data)
    else setTestError(res.error || '测试失败')
  }

  return (
    <div className="sn-ex">
      <button className="sn-links-toggle" onClick={() => setOpen(!open)} aria-expanded={open}>
        <span className="sn-links-caret">{open ? '▾' : '▸'}</span>
        🚫 排除客户{loaded ? ` (${config.terms.length}${config.enabled ? '' : '，已停用'})` : ''}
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
          <p className="sn-hint">
            客户取 short description 以 _ 分隔的第二段，包含名单里任一名字（不区分大小写）就排除。
            4 个字符以内的名字（如 HP、Dell）要求是独立的词，避免误伤 Pacer 这类。一行一个名字。
          </p>
          <textarea
            className="sn-ex-terms"
            rows={12}
            value={draft}
            disabled={!loaded}
            onChange={(e) => { setDraft(e.target.value); setDirty(true) }}
            spellCheck={false}
          />
          <div className="sn-links-form-actions">
            <button className="btn-primary sn-btn" onClick={saveTerms} disabled={!loaded || !dirty || saving}>
              {saving ? '保存中…' : '保存名单'}
            </button>
            <button className="btn-outline btn-sm" onClick={() => setDirty(false)} disabled={!dirty}>放弃修改</button>
            <span className="sn-save">{draftTerms().length} 个名字</span>
          </div>

          <div className="sn-ex-test">
            <strong>试一试</strong>
            <span className="sn-hint">粘贴几条 short description（一行一条），按上面文本框里的名单看会不会被排除，不需要连接 ServiceNow。</span>
            <textarea
              rows={4}
              value={samples}
              placeholder={SAMPLE_HINT}
              onChange={(e) => setSamples(e.target.value)}
              spellCheck={false}
            />
            <div className="sn-links-form-actions">
              <button className="btn-outline btn-sm" onClick={test} disabled={testing || !samples.trim()}>
                {testing ? '测试中…' : '测试'}
              </button>
              {testError && <span className="sn-links-error">{testError}</span>}
            </div>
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
                      <td>{r.excluded ? `排除（命中 ${r.matched}）` : '保留'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
