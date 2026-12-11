document.addEventListener('DOMContentLoaded', () => {
	const form = document.getElementById('legalDocumentsForm')
	const payload = document.getElementById('legalEditorInitial')
	if (!form || !payload) return

	let initial = {}
	try { initial = JSON.parse(payload.textContent || '{}') } catch { initial = {} }
	const editors = new Map()

	function makeElement(tag, children = []) {
		const element = document.createElement(tag)
		children.forEach(child => element.append(child))
		return element
	}

	function renderNode(node) {
		if (!node || typeof node !== 'object') return document.createTextNode('')
		if (node.type === 'text' || node.type === 'emoji') return document.createTextNode(node.text || node.fallback || '')
		if (node.type === 'br') return document.createElement('br')
		const children = (node.children || []).map(renderNode)
		const tags = { bold: 'strong', italic: 'em', underline: 'u', code: 'code', paragraph: 'p', quote: 'blockquote' }
		if (tags[node.type]) return makeElement(tags[node.type], children)
		if (node.type === 'heading') return makeElement(`h${Math.max(1, Math.min(6, Number(node.level) || 3))}`, children)
		if (node.type === 'link') {
			try {
				const url = new URL(node.href)
				if (url.protocol === 'https:') {
					const link = makeElement('a', children)
					link.href = url.href
					link.rel = 'noopener noreferrer'
					return link
				}
			} catch { /* Invalid stored links are displayed as plain text. */ }
			return makeElement('span', children)
		}
		if (node.type === 'list') {
			const list = document.createElement(node.ordered ? 'ol' : 'ul')
			;(node.items || []).forEach(item => list.append(makeElement('li', (item || []).map(renderNode))))
			return list
		}
		if (node.type === 'table') {
			const table = document.createElement('table')
			const body = document.createElement('tbody')
			;(node.rows || []).forEach(row => {
				const tr = document.createElement('tr')
				;(row || []).forEach(cell => tr.append(makeElement('td', (cell || []).map(renderNode))))
				body.append(tr)
			})
			table.append(body)
			return table
		}
		if (node.type === 'details') {
			const details = document.createElement('details')
			const summary = document.createElement('summary')
			summary.textContent = node.title || 'Подробнее'
			details.append(summary, ...children)
			return details
		}
		return makeElement('span', children)
	}

	function fillEditor(editor, nodes) {
		editor.replaceChildren(...(Array.isArray(nodes) ? nodes.map(renderNode) : []))
	}

	function hasText(nodes) {
		return nodes.some(node => node.type === 'text' ? node.text.trim() : node.type === 'emoji' || node.type === 'br' || node.type === 'table' || node.type === 'list' || (node.children && hasText(node.children)))
	}

	function serializeNode(node) {
		if (node.nodeType === Node.TEXT_NODE) {
			return node.nodeValue ? [{ type: 'text', text: node.nodeValue }] : []
		}
		if (node.nodeType !== Node.ELEMENT_NODE) return []
		const tag = node.tagName.toLowerCase()
		if (tag === 'br') return [{ type: 'br' }]
		const children = serializeChildren(node)
		if (['h1', 'h2', 'h3', 'h4', 'h5', 'h6'].includes(tag)) {
			return hasText(children) ? [{ type: 'heading', level: Number(tag.slice(1)), children }] : []
		}
		if (tag === 'p' || tag === 'div') return hasText(children) ? [{ type: 'paragraph', children }] : []
		if (tag === 'strong' || tag === 'b') return [{ type: 'bold', children }]
		if (tag === 'em' || tag === 'i') return [{ type: 'italic', children }]
		if (tag === 'u') return [{ type: 'underline', children }]
		if (tag === 'code' || tag === 'pre') return [{ type: 'code', children }]
		if (tag === 'blockquote') return [{ type: 'quote', children }]
		if (tag === 'a') {
			try {
				const href = new URL(node.getAttribute('href') || '', window.location.origin)
				if (href.protocol === 'https:') return [{ type: 'link', href: href.href, children }]
			} catch { /* An invalid link loses the anchor, not its text. */ }
			return children
		}
		if (tag === 'ul' || tag === 'ol') {
			const items = [...node.children].filter(item => item.tagName === 'LI').map(item => serializeChildren(item)).filter(hasText)
			return items.length ? [{ type: 'list', ordered: tag === 'ol', items }] : []
		}
		if (tag === 'table') {
			const rows = [...node.querySelectorAll('tr')].slice(0, 30).map(row =>
				[...row.children].filter(cell => cell.tagName === 'TD' || cell.tagName === 'TH').slice(0, 6).map(cell => serializeChildren(cell))
			)
			const width = rows[0]?.length || 0
			if (rows.length && width && rows.every(row => row.length === width)) return [{ type: 'table', rows }]
			return children
		}
		if (tag === 'details') {
			const summary = node.querySelector(':scope > summary')
			const body = [...node.childNodes].filter(child => child !== summary).flatMap(serializeNode)
			return summary && hasText(body) ? [{ type: 'details', title: summary.textContent.trim() || 'Подробнее', children: body }] : body
		}
		return children
	}

	function serializeChildren(element) {
		return [...element.childNodes].flatMap(serializeNode)
	}

	function safePasteNode(source) {
		if (source.nodeType === Node.TEXT_NODE) return document.createTextNode(source.nodeValue || '')
		if (source.nodeType !== Node.ELEMENT_NODE) return document.createDocumentFragment()
		const tag = source.tagName.toLowerCase()
		const allowed = new Set(['p', 'div', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'strong', 'b', 'em', 'i', 'u', 'code', 'pre', 'blockquote', 'a', 'ul', 'ol', 'li', 'table', 'thead', 'tbody', 'tfoot', 'tr', 'td', 'th', 'details', 'summary'])
		const children = [...source.childNodes].map(safePasteNode)
		const style = source.getAttribute('style') || ''
		const applyInlineStyles = element => {
			let output = element
			if (/font-weight\s*:\s*(bold|[6-9]00)/i.test(style)) output = makeElement('strong', [output])
			if (/font-style\s*:\s*italic/i.test(style)) output = makeElement('em', [output])
			if (/text-decoration(?:-line)?\s*:[^;]*underline/i.test(style)) output = makeElement('u', [output])
			return output
		}
		if (!allowed.has(tag)) {
			const fragment = document.createDocumentFragment()
			children.forEach(child => fragment.append(child))
			return applyInlineStyles(fragment)
		}
		const element = document.createElement(tag)
		if (tag === 'a') {
			try {
				const url = new URL(source.getAttribute('href') || '', window.location.origin)
				if (url.protocol === 'https:') element.href = url.href
			} catch { /* Keep only the link text. */ }
		}
		children.forEach(child => element.append(child))
		return applyInlineStyles(element)
	}

	document.querySelectorAll('[data-legal-editor]').forEach(editor => {
		const kind = editor.dataset.legalEditor
		editors.set(kind, editor)
		fillEditor(editor, initial[kind] || [])
		editor.addEventListener('paste', event => {
			const html = event.clipboardData?.getData('text/html')
			const text = event.clipboardData?.getData('text/plain') || ''
			if (!html) {
				if (!text) return
				event.preventDefault()
				document.execCommand('insertText', false, text)
				return
			}
			event.preventDefault()
			const parsed = new DOMParser().parseFromString(html, 'text/html')
			const fragment = document.createDocumentFragment()
			;[...parsed.body.childNodes].forEach(node => fragment.append(safePasteNode(node)))
			const selection = window.getSelection()
			if (selection?.rangeCount && editor.contains(selection.anchorNode)) {
				const range = selection.getRangeAt(0)
				range.deleteContents()
				range.insertNode(fragment)
				range.collapse(false)
				selection.removeAllRanges()
				selection.addRange(range)
			} else editor.append(fragment)
		})
	})

	document.querySelectorAll('.legal-toolbar').forEach(toolbar => {
		const editor = toolbar.closest('.legal-editor-card')?.querySelector('[data-legal-editor]')
		if (!editor) return
		toolbar.querySelectorAll('button').forEach(button => {
			button.addEventListener('mousedown', event => event.preventDefault())
			button.addEventListener('click', () => {
				editor.focus()
				if (button.dataset.action === 'link') {
					const entered = window.prompt('HTTPS-ссылка')
					if (!entered) return
					try {
						const url = new URL(entered)
						if (url.protocol !== 'https:') throw new Error()
						document.execCommand('createLink', false, url.href)
					} catch { window.alert('Укажите корректную ссылку, начинающуюся с https://') }
					return
				}
				const command = button.dataset.command
				if (command) document.execCommand(command, false, button.dataset.value || null)
			})
		})
	})

	form.addEventListener('submit', event => {
		for (const [kind, editor] of editors) {
			const nodes = serializeChildren(editor)
			if (!hasText(nodes)) {
				event.preventDefault()
				window.alert(`Заполните документ: ${kind === 'offer' ? 'пользовательское соглашение' : 'политика конфиденциальности'}.`)
				editor.focus()
				return
			}
			const hidden = form.querySelector(`[data-legal-payload="${kind}"]`)
			if (hidden) hidden.value = JSON.stringify(nodes)
		}
	})
})
