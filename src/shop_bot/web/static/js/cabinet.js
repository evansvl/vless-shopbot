(() => {
	const body = document.body
	const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || ''
	const state = { csrf: '', data: null, quote: null, tab: 'overview', busy: false, loginOptions: null, pendingInitData: null, pendingDeepLinkToken: null, pollTimer: null, polling: false }
	const $ = selector => document.querySelector(selector)
	const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char])
	const money = (value, currency = 'RUB') => {
		const amount = Number(value || 0)
		try { return new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 }).format(amount) + (currency === 'RUB' ? ' ₽' : ` ${currency}`) }
		catch { return `${value} ${currency}` }
	}
	const date = value => {
		if (!value) return '—'
		const parsed = new Date(value)
		return Number.isNaN(parsed.getTime()) ? '—' : new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', year: 'numeric' }).format(parsed)
	}
	const statusLabel = value => ({ active: 'Активна', ACTIVE: 'Активна', expired: 'Истекла', revoked: 'Отключена', revocation_pending: 'Отключается', suspended: 'Приостановлена', suspension_pending: 'Приостанавливается', limited: 'Ограничена', disputed: 'Проверяется', provisioning_pending: 'Подключается', awaiting_payment: 'Ожидает оплаты', paid: 'Оплачено', fulfilled: 'Выполнен', canceled: 'Отменён', expired_payment: 'Срок оплаты истёк', failed: 'Ошибка оплаты', pending: 'Обрабатывается', provisioning: 'Подключается' })[value] || value || 'Статус уточняется'
	const toast = (message, kind = '') => {
		const element = $('#toast')
		element.textContent = message
		element.className = `toast visible ${kind}`
		clearTimeout(toast.timer)
		toast.timer = setTimeout(() => element.className = 'toast', 2600)
	}
	const notice = (message, kind = 'info') => {
		const stack = $('#noticeStack')
		stack.innerHTML = `<div class="notice ${kind}">${esc(message)}</div>`
		if (kind === 'success') setTimeout(() => { stack.innerHTML = '' }, 3200)
	}
	const api = async (path, method = 'GET', payload = null) => {
		const headers = { 'X-CSRFToken': csrfToken, 'Accept': 'application/json' }
		const options = { method, headers, credentials: 'same-origin' }
		if (payload !== null) {
			headers['Content-Type'] = 'application/json'
			if (state.csrf) headers['X-Cabinet-CSRF'] = state.csrf
			options.body = JSON.stringify(payload)
		}
		const response = await fetch(path, options)
		const type = response.headers.get('content-type') || ''
		const result = type.includes('application/json') ? await response.json() : null
		if (!response.ok) {
			const error = new Error(result?.error || 'Не удалось выполнить запрос.')
			error.status = response.status
			error.code = result?.code
			throw error
		}
		return result
	}
	const safeLink = value => {
		try {
			const url = new URL(value)
			return url.protocol === 'https:' && !url.username && !url.password ? url.href : null
		} catch { return null }
	}
	const setTab = name => {
		state.tab = name
		document.querySelectorAll('.nav-chip').forEach(button => button.classList.toggle('active', button.dataset.tab === name))
		document.querySelectorAll('.tab-page').forEach(panel => panel.classList.toggle('active', panel.id === `tab-${name}`))
		$('#cabinetApp').scrollIntoView({ behavior: 'smooth', block: 'start' })
	}
	const subscriptionCard = (sub, index) => {
		const url = sub.connection_url || ''
		const name = sub.product_name || sub.name || `Подписка ${index + 1}`
		const limit = sub.devices_limit ? `${sub.devices?.length || 0} / ${sub.devices_limit}` : `${sub.devices?.length || 0}`
		const traffic = sub.traffic_limit_bytes && Number(sub.traffic_limit_bytes) > 0
			? `${formatBytes(sub.traffic_bytes)} / ${formatBytes(sub.traffic_limit_bytes)}` : 'Без ограничений'
		return `<article class="subscription-card">
			<div class="subscription-head"><div class="subscription-title"><span class="vpn-mark">⌁</span><div><h3>${esc(name)}</h3><small>Подписка · ${esc(date(sub.expires_at))}</small></div></div><span class="status-pill ${esc(sub.status)}">${esc(statusLabel(sub.status))}</span></div>
			<div class="subscription-meta"><span>Действует до<strong>${esc(date(sub.expires_at))}</strong></span><span>Устройства<strong>${esc(limit)}</strong></span><span>Трафик<strong>${esc(traffic)}</strong></span></div>
			${url ? `<div class="connection-row"><span class="connection-value">${esc(url)}</span><button class="small-button" type="button" data-copy="${esc(url)}">Копировать</button></div>` : `<div class="notice">Ссылка подключения появится после завершения настройки.</div>`}
			<div class="connection-actions"><button class="small-button" type="button" data-qr="${esc(sub.id)}" ${url ? '' : 'disabled'}>QR-код</button><button class="small-button" type="button" data-devices="${esc(sub.id)}">Устройства</button><button class="small-button" type="button" data-renew="${esc(sub.id)}">Продлить</button><button class="small-button" type="button" data-switch="${esc(sub.id)}">Сменить тариф</button><button class="small-button" type="button" data-rotate="${esc(sub.id)}">Перевыпустить ссылку</button></div>
			<div class="qr-view" data-qr-view="${esc(sub.id)}" hidden><img alt="QR-код подписки" loading="lazy" src="/cabinet/api/subscriptions/${encodeURIComponent(sub.id)}/qr" /><p>Отсканируйте QR-код в приложении для подключения.</p></div>
			<div class="device-box" data-device-box="${esc(sub.id)}" hidden></div>
		</article>`
	}
	const formatBytes = value => {
		const amount = Number(value)
		if (!Number.isFinite(amount) || amount < 0) return '—'
		if (amount === 0) return '0 Б'
		const units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ']
		const index = Math.min(Math.floor(Math.log(amount) / Math.log(1024)), units.length - 1)
		return `${(amount / (1024 ** index)).toFixed(index > 1 ? 1 : 0)} ${units[index]}`
	}
	const renderData = () => {
		const data = state.data
		if (!data) return
		const username = data.account?.telegram_username ? `@${data.account.telegram_username}` : `ID ${data.account?.telegram_id || ''}`
		$('#accountMenu').hidden = false
		$('#accountName').textContent = username
		$('#accountAvatar').textContent = (data.account?.telegram_username || data.account?.telegram_id || 'V').charAt(0).toUpperCase()
		$('#welcomeName').textContent = data.account?.telegram_username ? `@${data.account.telegram_username}` : 'друг'
		const active = (data.subscriptions || []).filter(item => ['active', 'ACTIVE', 'limited', 'provisioning_pending'].includes(item.status))
		const expires = active.map(item => item.expires_at).filter(Boolean).sort()[0]
		$('#summaryGrid').innerHTML = `
			<article class="summary-card"><div class="summary-label"><span class="summary-icon">⌁</span>Подписки</div><strong class="summary-value">${data.subscriptions?.length || 0} <small>всего</small></strong></article>
			<article class="summary-card"><div class="summary-label"><span class="summary-icon">✓</span>Статус</div><strong class="summary-value">${active.length ? 'Активна' : 'Нет доступа'}</strong></article>
			<article class="summary-card"><div class="summary-label"><span class="summary-icon">◷</span>Ближайшее окончание</div><strong class="summary-value">${esc(date(expires))}</strong></article>`
		const cards = (data.subscriptions || []).map(subscriptionCard).join('')
		$('#overviewSubscriptions').innerHTML = cards
		$('#allSubscriptions').innerHTML = cards
		$('#overviewEmpty').hidden = (data.subscriptions || []).length > 0
		$('#subscriptionsEmpty').hidden = (data.subscriptions || []).length > 0
		$('#trialTile').hidden = !data.trial_enabled || (data.subscriptions || []).length > 0
		$('#bonusBalance').textContent = money(data.bonus_balance)
		$('#referralCount').textContent = String(data.referral?.invited_count || 0)
		$('#referralReward').textContent = `Начислено: ${money(data.referral?.rewarded_amount || 0, data.referral?.currency || 'RUB')}`
		$('#referralLink').value = data.referral?.referral_url || data.referral?.website_referral_url || ''
		const activePromo = data.active_promo
		$('#activePromoCard').hidden = !activePromo
		if (activePromo) {
			$('#activePromoCode').textContent = activePromo.code || ''
			$('#activePromoText').textContent = activePromo.unavailable_reason || `Награда: ${activePromo.reward_type || 'скидка'}.`
			const canClaim = activePromo.reward_type === 'free_days' && activePromo.available !== false
			const targets = data.promo_claim_targets || []
			const claimWrap = $('#promoClaimWrap')
			claimWrap.hidden = !canClaim
			if (canClaim) {
				claimWrap.innerHTML = `${targets.length > 1 ? `<label class="eyebrow" for="promoTarget">Куда добавить дни?</label><select id="promoTarget" class="promo-target">${targets.map(id => { const sub = data.subscriptions.find(item => item.id === id); return `<option value="${esc(id)}">${esc(sub?.product_name || sub?.name || id)}</option>` }).join('')}</select>` : ''}<button class="primary-button" id="claimPromoButton" type="button">Активировать подарок <span>→</span></button>`
			}
		}
		renderPayments(data.orders || [])
		renderHelp(data)
		setupShop(data)
	}
	const renderPayments = orders => {
		const list = $('#paymentList')
		$('#paymentsEmpty').hidden = orders.length > 0
		list.innerHTML = orders.map(order => {
			const provider = ({ platega: 'Platega', cryptobot: 'CryptoBot', telegram_stars: 'Telegram Stars' })[order.provider] || order.provider || 'Оплата'
			const state = order.status || order.checkout_state
			const open = order.checkout_url ? `<a class="payment-open" target="_blank" rel="noopener noreferrer" href="${esc(order.checkout_url)}">Продолжить оплату ↗</a>` : (order.provider === 'telegram_stars' && ['awaiting_payment', 'paid'].includes(state) ? '<small>Счёт отправлен в чат с ботом</small>' : '')
			return `<div class="payment-row"><div><strong>${esc(order.name)}</strong><small>${esc(provider)} · ${esc(date(order.created_at))}</small>${open}</div><strong>${esc(money(order.amount, order.currency))}</strong><span class="payment-status ${esc(state)}">${esc(statusLabel(state))}</span></div>`
		}).join('')
	}
	const renderHelp = data => {
		const entries = [
			['android_url', 'Android', '▯'], ['ios_url', 'iPhone и iPad', '▯'], ['windows_url', 'Windows', '▤'], ['linux_url', 'Linux', '⌘'],
		].map(([key, label, icon]) => {
			const href = safeLink(data.instructions?.[key])
			return href ? `<a class="help-link" href="${esc(href)}" target="_blank" rel="noopener noreferrer"><span>${icon}</span><strong>Инструкция · ${label} ↗</strong></a>` : ''
		}).join('')
		const support = safeLink(data.support_url)
		$('#helpGrid').innerHTML = `${entries}${support ? `<a class="help-link" href="${esc(support)}" target="_blank" rel="noopener noreferrer"><span>✉</span><strong>Написать в поддержку ↗</strong></a>` : ''}`
	}
	const currentSubscription = () => {
		const id = $('#subscriptionSelect')?.value
		return state.data?.subscriptions?.find(item => item.id === id) || state.data?.subscriptions?.[0] || null
	}
	const setupShop = data => {
		const action = $('#shopAction')
		const subscriptionWrap = $('#subscriptionSelectWrap')
		const subscriptionSelect = $('#subscriptionSelect')
		const productSelect = $('#productSelect')
		const availableProducts = data.products || []
		const subscriptions = data.subscriptions || []
		const methods = (data.payment_methods || []).filter(item => item.available)
		const previousAction = action.value
		action.innerHTML = subscriptions.length
			? '<option value="renew">Продлить подписку</option><option value="change">Сменить тариф</option>'
			: '<option value="purchase">Купить подписку</option>'
		if ([...action.options].some(option => option.value === previousAction)) action.value = previousAction
		if (!action.dataset.ready) {
			subscriptionSelect.innerHTML = subscriptions.map(sub => `<option value="${esc(sub.id)}">${esc(sub.product_name || sub.name)}</option>`).join('')
			action.dataset.ready = '1'
		}
		subscriptionSelect.innerHTML = subscriptions.map(sub => `<option value="${esc(sub.id)}">${esc(sub.product_name || sub.name)}</option>`).join('')
		subscriptionWrap.hidden = !subscriptions.length
		const updateProducts = () => {
			const selected = currentSubscription()
			const visible = action.value === 'renew' && selected
				? availableProducts.filter(item => item.id === selected.product_id)
				: availableProducts
			productSelect.innerHTML = visible.map(item => `<option value="${esc(item.id)}">${esc(item.name)} · ${esc(money(item.price, item.currency))}</option>`).join('')
			if (selected && action.value === 'renew') productSelect.value = selected.product_id || productSelect.value
			updatePeriods()
		}
		const updatePeriods = () => {
			const product = availableProducts.find(item => item.id === productSelect.value)
			const periods = product?.periods || []
			$('#periodSelect').innerHTML = periods.map(period => `<option value="${Number(period.days)}">${Number(period.days)} дней${period.months ? ` · ${esc(period.months)} мес.` : ''} · ${esc(money(period.price || Number(product.price) * Number(period.months || 1), product.currency))}</option>`).join('')
		}
		action.onchange = updateProducts
		subscriptionSelect.onchange = updateProducts
		productSelect.onchange = updatePeriods
		if (!availableProducts.length) productSelect.innerHTML = '<option value="">Нет доступных тарифов</option>'
		else updateProducts()
		$('#paymentSelect').innerHTML = methods.map(item => `<option value="${esc(item.id)}">${esc(item.label)}</option>`).join('') || '<option value="">Сейчас нет доступных способов оплаты</option>'
		$('#useBonus').disabled = Number(data.bonus_balance || 0) <= 0
		$('#bonusHint').textContent = Number(data.bonus_balance || 0) > 0 ? `доступно ${money(data.bonus_balance)}` : 'пока нет'
		$('#promoCode').value = data.active_promo?.code || ''
		$('#quoteButton').disabled = !availableProducts.length || !methods.length
	}
	const loadData = async () => {
		$('#loadingState').hidden = false
		$('#loginState').hidden = true
		$('#cabinetApp').hidden = true
		state.data = await api('/cabinet/api/data')
		renderData()
		$('#loadingState').hidden = true
		$('#cabinetApp').hidden = false
	}
	const setError = message => {
		$('#loadingState').hidden = true
		$('#cabinetApp').hidden = true
		$('#loginState').hidden = false
		$('#loginHint').className = 'notice notice-info'
		$('#loginHint').textContent = message
		$('#retryLoginButton').hidden = false
	}
	const fetchLoginOptions = async () => {
		if (!state.loginOptions) state.loginOptions = await api('/cabinet/api/login-options')
		return state.loginOptions
	}
	const clearPendingLogin = () => {
		if (state.pollTimer) clearInterval(state.pollTimer)
		state.pollTimer = null
		state.polling = false
		state.pendingInitData = null
		state.pendingDeepLinkToken = null
		try { sessionStorage.removeItem('vless-shop-login-token') } catch { /* Private browsing may disable storage. */ }
	}
	const showLegalConsent = () => {
		const docs = state.loginOptions?.legal?.documents || []
		if (!state.loginOptions?.legal?.configured || docs.length !== 2) {
			clearPendingLogin()
			$('#deepLinkPending').hidden = true
			$('#deepLinkStart').hidden = false
			setError('В базе сервиса ещё не опубликованы пользовательское соглашение и политика конфиденциальности. Вход и регистрация включатся после их настройки.')
			return
		}
		const box = $('#legalConsent')
		const draftNotice = state.loginOptions?.legal?.draft
			? '<p class="consent-warning">Сейчас опубликованы тестовые заглушки. Перед публичным запуском владелец должен заменить их утверждёнными документами.</p>'
			: ''
		box.innerHTML = `<p class="consent-title">Перед созданием аккаунта</p><p class="consent-copy">Ознакомьтесь с документами и подтвердите согласие.</p>${draftNotice}${docs.map(doc => {
			const url = safeLink(doc.url)
			const title = doc.document_type === 'offer' ? 'Пользовательское соглашение' : 'Политика конфиденциальности'
			return `<label class="consent-item"><input type="checkbox" data-legal-consent="${esc(doc.document_type)}" /><span>Я ознакомился(ась) с <a href="${esc(url || '#')}" target="_blank" rel="noopener noreferrer">${title}</a> <small>· версия ${esc(doc.version)}</small></span></label>`
		}).join('')}<button class="primary-button full-button" id="acceptLegalButton" type="button" disabled>Продолжить вход <span>→</span></button>`
		box.hidden = false
		$('#deepLinkStart').hidden = true
		const button = $('#acceptLegalButton')
		const checks = [...box.querySelectorAll('[data-legal-consent]')]
		checks.forEach(check => check.addEventListener('change', () => { button.disabled = !checks.every(item => item.checked) }))
		button.addEventListener('click', async () => {
			const accepted = checks.every(item => item.checked)
			if (!accepted) return
			button.disabled = true
			button.textContent = 'Выполняем вход…'
			try {
				await completeLogin(true)
			} catch (error) {
				button.disabled = false
				button.textContent = 'Продолжить вход →'
				box.hidden = true
				$('#deepLinkStart').hidden = false
				$('#deepLinkPending').hidden = true
				clearPendingLogin()
				setError(error.message)
			}
		})
	}
	const completeLogin = async legalAccepted => {
		const docs = state.loginOptions?.legal?.documents || null
		let result
		if (state.pendingInitData) {
			result = await api('/cabinet/api/auth', 'POST', {
				init_data: state.pendingInitData,
				legal_accepted: legalAccepted,
				documents: legalAccepted ? docs : null,
			})
		} else if (state.pendingDeepLinkToken) {
			result = await api('/cabinet/api/auth/deep-link/complete', 'POST', {
				token: state.pendingDeepLinkToken,
				legal_accepted: legalAccepted,
				documents: legalAccepted ? docs : null,
			})
		} else {
			throw new Error('Время входа истекло. Запустите авторизацию через Telegram ещё раз.')
		}
		state.csrf = result.csrf_token
		clearPendingLogin()
		$('#legalConsent').hidden = true
		await loadData()
	}
	const finishDeepLinkLogin = async () => {
		try {
			await completeLogin(false)
		} catch (error) {
			if (error.code === 'legal_consent_required') {
				try { await fetchLoginOptions() } catch (optionsError) { return setError(optionsError.message) }
				return showLegalConsent()
			}
			clearPendingLogin()
			$('#deepLinkPending').hidden = true
			$('#deepLinkStart').hidden = false
			setError(error.message)
		}
	}
	const pollDeepLinkStatus = async () => {
		if (!state.pendingDeepLinkToken || state.polling) return
		state.polling = true
		try {
			const result = await api(`/cabinet/api/auth/deep-link/${encodeURIComponent(state.pendingDeepLinkToken)}`)
			if (result.code) $('#deepLinkCode').textContent = result.code
			if (result.status === 'approved') {
				if (state.pollTimer) clearInterval(state.pollTimer)
				state.pollTimer = null
				$('#deepLinkStatus').textContent = 'Подтверждено. Открываем кабинет…'
				await finishDeepLinkLogin()
			} else if (result.status === 'expired') {
				clearPendingLogin()
				$('#deepLinkPending').hidden = true
				$('#deepLinkStart').hidden = false
				setError('Время подтверждения истекло. Запустите вход через Telegram ещё раз.')
			} else {
				$('#deepLinkStatus').textContent = document.visibilityState === 'visible'
					? 'Ожидаем подтверждение в Telegram…'
					: 'Вернитесь в эту вкладку после подтверждения в Telegram.'
			}
		} catch (error) {
			if ([400, 401, 409].includes(error.status)) {
				clearPendingLogin()
				$('#deepLinkPending').hidden = true
				$('#deepLinkStart').hidden = false
				setError(error.message)
			} else {
				$('#deepLinkStatus').textContent = error.message
			}
		} finally {
			state.polling = false
		}
	}
	const startDeepLinkPolling = () => {
		if (state.pollTimer) clearInterval(state.pollTimer)
		state.pollTimer = setInterval(pollDeepLinkStatus, 2500)
		pollDeepLinkStatus()
	}
	const beginDeepLinkLogin = async () => {
		const button = $('#beginLoginButton')
		if (state.busy) return
		state.busy = true
		button.disabled = true
		button.textContent = 'Создаём запрос…'
		try {
			const flow = await api('/cabinet/api/auth/deep-link', 'POST', {})
			const url = safeLink(flow.url)
			if (!url) throw new Error('Не удалось сформировать ссылку для входа через Telegram.')
			state.pendingDeepLinkToken = flow.token
			try { sessionStorage.setItem('vless-shop-login-token', flow.token) } catch { /* Polling works until the page closes. */ }
			$('#deepLinkCode').textContent = flow.code
			$('#deepLinkButton').href = url
			$('#deepLinkStatus').textContent = 'Откройте Telegram, сверьте код и подтвердите вход.'
			$('#deepLinkStart').hidden = true
			$('#deepLinkPending').hidden = false
			$('#legalConsent').hidden = true
			startDeepLinkPolling()
		} catch (error) {
			setError(error.message)
		} finally {
			state.busy = false
			button.disabled = false
			button.textContent = 'Продолжить через Telegram ↗'
		}
	}
	const restoreDeepLink = async () => {
		let token = ''
		try { token = sessionStorage.getItem('vless-shop-login-token') || '' } catch { /* Storage may be blocked. */ }
		if (!/^[A-Za-z0-9_-]{32,64}$/.test(token)) return false
		state.pendingDeepLinkToken = token
		$('#deepLinkStart').hidden = true
		$('#deepLinkPending').hidden = false
		const username = state.loginOptions?.bot_username
		const link = username ? safeLink(`https://t.me/${encodeURIComponent(username)}?start=web_${token}`) : null
		$('#deepLinkButton').hidden = !link
		if (link) $('#deepLinkButton').href = link
		$('#deepLinkCode').textContent = '••••••'
		$('#deepLinkStatus').textContent = 'Проверяем запрос входа…'
		startDeepLinkPolling()
		return true
	}
	const setupBrowserLogin = async () => {
		try {
			const options = await fetchLoginOptions()
			if (!options.legal?.configured) {
				setError('Для входа нужны опубликованные пользовательское соглашение и политика конфиденциальности. Сейчас эти документы не настроены.')
				return
			}
			if (!options.telegram_deep_link_enabled || !options.bot_username) {
				setError('Вход с сайта пока не настроен. Откройте личный кабинет из меню бота в Telegram.')
				return
			}
			setError('Подтвердите вход через Telegram, и кабинет откроется здесь.')
			$('#telegramLoginPanel').hidden = false
			$('#deepLinkStart').hidden = false
			$('#deepLinkPending').hidden = true
			$('#deepLinkButton').hidden = false
			$('#legalConsent').hidden = true
			if (!await restoreDeepLink()) clearPendingLogin()
		} catch (error) {
			setError(error.message)
		}
	}
	const login = async () => {
		const tg = window.Telegram?.WebApp
		tg?.ready()
		tg?.expand()
		const initData = tg?.initData || ''
		if (!initData) {
			await setupBrowserLogin()
			return
		}
		state.pendingInitData = initData
		try {
			await completeLogin(false)
		} catch (error) {
			if (error.code === 'legal_consent_required') {
				try { await fetchLoginOptions() } catch (optionsError) { return setError(optionsError.message) }
				return showLegalConsent()
			}
			clearPendingLogin()
			setError(error.message)
		}
	}
	const initialize = async () => {
		try {
			const auth = await api('/cabinet/api/session')
			state.csrf = auth.csrf_token
			await loadData()
		} catch (error) {
			if (error.status === 401) return login()
			setError(error.message)
		}
	}
	const loadDevices = async subscriptionId => {
		const box = document.querySelector(`[data-device-box="${CSS.escape(subscriptionId)}"]`)
		if (!box) return
		box.hidden = false
		box.innerHTML = '<span class="eyebrow">ЗАГРУЖАЕМ СПИСОК…</span>'
		try {
			const result = await api(`/cabinet/api/subscriptions/${encodeURIComponent(subscriptionId)}/devices`)
			const devices = (result.devices || []).filter(item => !item.revoked)
			box.innerHTML = `<h4>Устройства · ${devices.length}</h4>${result.error ? `<div class="notice">Список панели обновить не удалось.</div>` : ''}${devices.map(device => `<div class="device-row"><span>${esc(device.name || 'Устройство')}<small>${esc(device.platform || 'Платформа не определена')}</small></span><button class="small-button" type="button" data-revoke="${esc(subscriptionId)}" data-device-id="${esc(device.id)}" data-generation="${Number(device.generation)}">Отключить</button></div>`).join('') || '<small>Активных устройств нет.</small>'}`
		} catch (error) { box.innerHTML = `<div class="notice error">${esc(error.message)}</div>` }
	}
	const quoteOrder = async () => {
		if (state.busy) return
		const selectedSub = currentSubscription()
		const selectedProduct = state.data.products.find(item => item.id === $('#productSelect').value)
		let action = $('#shopAction').value
		if (action === 'change') {
			const oldProduct = state.data.products.find(item => item.id === selectedSub?.product_id)
			if (!selectedSub || !oldProduct || !selectedProduct || Number(oldProduct.tier_level) === Number(selectedProduct.tier_level)) {
				return toast('Выберите тариф другого уровня.')
			}
			action = Number(selectedProduct.tier_level) > Number(oldProduct.tier_level) ? 'upgrade' : 'downgrade'
		}
		const payload = {
			product_id: selectedProduct?.id,
			period_days: Number($('#periodSelect').value),
			action,
			subscription_id: selectedSub?.id || null,
			payment_method: $('#paymentSelect').value,
			use_bonus: $('#useBonus').checked,
			promo_code: $('#promoCode').value.trim() || null,
		}
		state.busy = true
		$('#quoteButton').disabled = true
		$('#quoteButton').textContent = 'Считаем…'
		try {
			const quote = await api('/cabinet/api/quote', 'POST', payload)
			state.quote = quote
			const lines = (quote.breakdown || []).map(line => `<div class="quote-line"><span>${esc(line.label)}</span><strong>${esc(money(line.amount, quote.currency))}</strong></div>`).join('')
			const method = state.data.payment_methods.find(item => item.id === payload.payment_method)?.label || payload.payment_method
			$('#quoteCard').innerHTML = `<span class="eyebrow">ЗАКАЗ · ${esc(quote.product_name || selectedProduct.name)}</span><div class="quote-total"><span>К оплате</span><strong>${esc(money(quote.total, quote.currency))}</strong></div><div class="quote-lines">${lines}<div class="quote-line"><span>Способ оплаты</span><strong>${esc(method)}</strong></div></div><p class="quote-expiry">Расчёт действует до ${esc(date(quote.expires_at))}. Цена зафиксирована на время оформления.</p><button class="primary-button full-button" id="payButton" type="button">Перейти к оплате <span>→</span></button>`
		} catch (error) { notice(error.message, 'error') }
		finally { state.busy = false; $('#quoteButton').disabled = false; $('#quoteButton').textContent = 'Рассчитать стоимость →' }
	}
	const createOrder = async () => {
		if (!state.quote || state.busy) return
		state.busy = true
		const button = $('#payButton')
		button.disabled = true
		button.textContent = 'Создаём заказ…'
		try {
			const order = await api('/cabinet/api/order', 'POST', { quote_id: state.quote.id })
			state.quote = null
			if (order.checkout_url) {
				if (window.Telegram?.WebApp?.openLink) window.Telegram.WebApp.openLink(order.checkout_url)
				else window.open(order.checkout_url, '_blank', 'noopener,noreferrer')
				notice('Счёт готов. После оплаты статус появится в разделе «Платежи».', 'success')
			} else if (order.payment_method?.id === 'telegram_stars' || order.provider === 'telegram_stars') {
				const botUrl = safeLink(body.dataset.botUrl)
				notice('Счёт Telegram Stars отправлен в чат с ботом.', 'success')
				if (botUrl && window.Telegram?.WebApp?.openTelegramLink) window.Telegram.WebApp.openTelegramLink(botUrl)
			} else {
				notice('Заказ создан. Обновите раздел «Платежи» чуть позже.', 'success')
			}
			await loadData()
			setTab('payments')
		} catch (error) { notice(error.message, 'error'); if (button) { button.disabled = false; button.textContent = 'Перейти к оплате →' } }
		finally { state.busy = false }
	}
	const applyPromo = async () => {
		const code = $('#promoCode').value.trim()
		if (!code) return toast('Введите промокод.')
		try {
			await api('/cabinet/api/promo', 'POST', { code })
			await loadData()
			setTab('bonuses')
			notice('Промокод активирован.', 'success')
		} catch (error) { notice(error.message, 'error') }
	}
	const claimPromo = async () => {
		const code = state.data?.active_promo?.code
		const sub = $('#promoTarget')?.value || null
		if (!confirm('Добавить бесплатные дни по этому промокоду?')) return
		try {
			await api('/cabinet/api/promo/claim', 'POST', { code, subscription_id: sub })
			await loadData()
			notice('Подарочные дни добавлены.', 'success')
		} catch (error) { notice(error.message, 'error') }
	}
	const activateTrial = async () => {
		if (!confirm('Активировать пробный период?')) return
		try {
			await api('/cabinet/api/trial', 'POST', {})
			await loadData()
			notice('Пробный период оформляется.', 'success')
		} catch (error) { notice(error.message, 'error') }
	}
	const copyText = async value => {
		try { await navigator.clipboard.writeText(value) }
		catch {
			const input = document.createElement('textarea')
			input.value = value; input.style.position = 'fixed'; input.style.opacity = '0'
			document.body.append(input); input.select(); document.execCommand('copy'); input.remove()
		}
		toast('Скопировано')
	}
	document.addEventListener('click', async event => {
		const nav = event.target.closest('[data-tab]')
		if (nav) return setTab(nav.dataset.tab)
		const goto = event.target.closest('[data-goto]')
		if (goto) return setTab(goto.dataset.goto)
		if (event.target.closest('#refreshButton') || event.target.closest('[data-refresh-data]')) {
			try { await loadData(); toast('Данные обновлены') } catch (error) { notice(error.message, 'error') }
		}
		const copyButton = event.target.closest('[data-copy]')
		if (copyButton) return copyText(copyButton.dataset.copy)
		const qrButton = event.target.closest('[data-qr]')
		if (qrButton) {
			const view = document.querySelector(`[data-qr-view="${CSS.escape(qrButton.dataset.qr)}"]`)
			if (view) view.hidden = !view.hidden
		}
		const devices = event.target.closest('[data-devices]')
		if (devices) await loadDevices(devices.dataset.devices)
		const renew = event.target.closest('[data-renew], [data-switch]')
		if (renew) {
			setTab('shop')
			const isSwitch = renew.hasAttribute('data-switch')
			$('#shopAction').value = isSwitch ? 'change' : 'renew'
			if ($('#subscriptionSelect')) $('#subscriptionSelect').value = renew.dataset.renew || renew.dataset.switch
			$('#shopAction').dispatchEvent(new Event('change'))
		}
		const revoke = event.target.closest('[data-revoke]')
		if (revoke) {
			if (!confirm('Отключить это устройство от подписки?')) return
			try {
				await api(`/cabinet/api/subscriptions/${encodeURIComponent(revoke.dataset.revoke)}/devices/revoke`, 'POST', {
					confirmed: true, device_id: revoke.dataset.deviceId, generation: Number(revoke.dataset.generation),
				})
				await loadDevices(revoke.dataset.revoke)
				toast('Запрос на отключение устройства отправлен')
			} catch (error) { notice(error.message, 'error') }
		}
		const rotate = event.target.closest('[data-rotate]')
		if (rotate) {
			if (!confirm('Создать новую ссылку подключения? Старая ссылка перестанет работать после обработки запроса.')) return
			try {
				await api(`/cabinet/api/subscriptions/${encodeURIComponent(rotate.dataset.rotate)}/rotate`, 'POST', { confirmed: true })
				notice('Перевыпуск ссылки поставлен в очередь. Обновите подписку чуть позже.', 'success')
			} catch (error) { notice(error.message, 'error') }
		}
		if (event.target.closest('#payButton')) await createOrder()
		if (event.target.closest('#claimPromoButton')) await claimPromo()
	})
	$('#quoteButton')?.addEventListener('click', quoteOrder)
	$('#applyPromoButton')?.addEventListener('click', applyPromo)
	$('#copyReferralButton')?.addEventListener('click', () => $('#referralLink').value && copyText($('#referralLink').value))
	$('#retryLoginButton')?.addEventListener('click', login)
	$('#beginLoginButton')?.addEventListener('click', beginDeepLinkLogin)
	$('#checkLoginButton')?.addEventListener('click', pollDeepLinkStatus)
	document.addEventListener('visibilitychange', () => {
		if (document.visibilityState === 'visible') pollDeepLinkStatus()
	})
	$('#trialButton')?.addEventListener('click', activateTrial)
	$('#logoutButton')?.addEventListener('click', async () => {
		try { await api('/cabinet/api/logout', 'POST', {}) } catch { /* Expired sessions are cleared locally below. */ }
		state.csrf = ''
		state.data = null
		$('#accountMenu').hidden = true
		if (window.Telegram?.WebApp?.initData) {
			setError('Вы вышли из кабинета. Чтобы войти снова, откройте его из меню бота в Telegram.')
		} else {
			state.loginOptions = null
			await setupBrowserLogin()
			setError('Вы вышли из кабинета. Войдите через Telegram, чтобы продолжить.')
		}
	})
	$('#paymentList')?.addEventListener('click', event => {
		const link = event.target.closest('a.payment-open')
		if (link && window.Telegram?.WebApp?.openLink) { event.preventDefault(); window.Telegram.WebApp.openLink(link.href) }
	})
	document.querySelectorAll('[data-goto]').forEach(button => button.addEventListener('click', () => setTab(button.dataset.goto)))
	if (body.dataset.botUrl) $('#openBotButton').href = body.dataset.botUrl
	initialize()
})()
