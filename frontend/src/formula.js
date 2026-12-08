// Cell formulas: "=" followed by additions of integers, "text" and [alias] references, with parentheses.
//   expr := term ('+' term)*      term := INTEGER | STRING | '[' alias ']' | '(' expr ')'
// A '+' chain containing any text is a concatenation ([A] + "+" + [B] -> "12+7"); otherwise it adds.
// Parentheses are evaluated first. Inside a STRING, "" is a literal quote.
// Aliases are the short names set on saved links. Parsed by hand; never evaluated as code.

const ALIAS_RE = /^[A-Za-z_][A-Za-z0-9_]*$/
const STRING_RE = /"(?:[^"]|"")*"/g
const MISSING_TEXT = '—'

const tokenize = (src) => {
  const tokens = []
  let i = 0
  while (i < src.length) {
    const ch = src[i]
    if (/\s/.test(ch)) { i += 1; continue }
    if (ch === '+' || ch === '(' || ch === ')') {
      tokens.push({ type: ch })
      i += 1
    } else if (ch === '[') {
      const end = src.indexOf(']', i)
      if (end < 0) return { error: '缺少 ]' }
      const alias = src.slice(i + 1, end).trim()
      if (!ALIAS_RE.test(alias)) return { error: alias ? `缩写 [${alias}] 格式不正确` : '[] 里没有缩写' }
      tokens.push({ type: 'var', alias })
      i = end + 1
    } else if (ch === '"') {
      let value = ''
      let j = i + 1
      for (;;) {
        if (j >= src.length) return { error: '文本缺少结束的引号 "' }
        if (src[j] === '"') {
          if (src[j + 1] !== '"') break
          value += '"'
          j += 2
        } else {
          value += src[j]
          j += 1
        }
      }
      tokens.push({ type: 'str', value })
      i = j + 1
    } else if (/\d/.test(ch)) {
      let j = i
      while (j < src.length && /\d/.test(src[j])) j += 1
      tokens.push({ type: 'num', value: Number(src.slice(i, j)) })
      i = j
    } else {
      return { error: `公式里只支持加法、括号、整数和 "文本"，遇到了「${ch}」` }
    }
  }
  return { tokens }
}

// Returns { ast, aliases } (aliases lower-cased, unique) or { error }.
export const parseFormula = (src) => {
  const { tokens, error } = tokenize(src)
  if (error) return { error }
  if (!tokens.length) return { error: '公式不能为空' }
  let pos = 0
  const aliases = new Set()

  const parseTerm = () => {
    const t = tokens[pos]
    if (!t) throw new Error('公式不完整')
    pos += 1
    if (t.type === 'num' || t.type === 'str') return t
    if (t.type === 'var') {
      aliases.add(t.alias.toLowerCase())
      return t
    }
    if (t.type === '(') {
      const inner = parseExpr()
      if (tokens[pos]?.type !== ')') throw new Error('括号不匹配')
      pos += 1
      return inner
    }
    throw new Error(t.type === ')' ? '括号不匹配' : '+ 前后需要有内容')
  }

  const parseExpr = () => {
    const terms = [parseTerm()]
    while (tokens[pos]?.type === '+') {
      pos += 1
      terms.push(parseTerm())
    }
    return { type: 'add', terms }
  }

  try {
    const ast = parseExpr()
    if (pos < tokens.length) throw new Error(tokens[pos].type === ')' ? '括号不匹配' : '公式里缺少 +')
    return { ast, aliases: [...aliases] }
  } catch (e) {
    return { error: e.message }
  }
}

const isText = (node) => node.type === 'str' || (node.type === 'add' && node.terms.some(isText))

// getValue(alias) -> number, or null when that variable has no data. Missing variables are reported.
// A sum counts them as 0 so callers can show a partial total. In text a missing variable shows as "—";
// a sum nested in text with a missing variable is "—" as a whole, not a misleading partial number.
// Returns { kind: 'number', value: number, missing } or { kind: 'text', value: string, missing }.
export const evaluateFormula = (ast, getValue) => {
  const missing = new Set()
  let holes = 0
  const walk = (node, nested) => {
    if (node.type === 'num' || node.type === 'str') return node.value
    if (node.type === 'var') {
      const v = getValue(node.alias.toLowerCase())
      if (v === null || v === undefined) { missing.add(node.alias); holes += 1; return null }
      return v
    }
    const before = holes
    if (isText(node)) {
      return node.terms.map((t) => { const v = walk(t, true); return v === null ? MISSING_TEXT : String(v) }).join('')
    }
    const sum = node.terms.reduce((s, t) => s + (walk(t, nested) ?? 0), 0)
    return nested && holes > before ? null : sum
  }
  const value = walk(ast, false)
  return { kind: isText(ast) ? 'text' : 'number', value, missing: [...missing] }
}

export const formulaMentions = (formula, alias) =>
  !!alias && new RegExp(`\\[\\s*${alias}\\s*\\]`, 'i').test(formula.replace(STRING_RE, ''))
