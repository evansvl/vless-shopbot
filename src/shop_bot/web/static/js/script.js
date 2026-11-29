document.addEventListener('DOMContentLoaded', () => {
	function initializePasswordToggles() {
		document.querySelectorAll('.toggle-password').forEach(button => {
			const input = button.closest('.form-group')?.querySelector('input')
			if (!input) return

			const updateLabel = () => {
				const visible = input.type === 'text'
					button.textContent = visible ? 'Скрыть' : 'Показать'
					button.setAttribute('aria-label', visible ? 'Скрыть пароль' : 'Показать пароль')
					button.setAttribute('aria-pressed', String(visible))
			}

			updateLabel()
			button.addEventListener('click', () => {
				input.type = input.type === 'password' ? 'text' : 'password'
				updateLabel()
			})
		})
	}

	function setupBotControlForms() {
		document
			.querySelectorAll(
				'form[action*="start-shop-bot"], form[action*="stop-shop-bot"], form[action*="start-support-bot"], form[action*="stop-support-bot"]'
			)
			.forEach(form => {
				form.addEventListener('submit', () => {
					const button = form.querySelector('button[type="submit"]')
					if (!button) return

					button.disabled = true
					button.textContent = form.action.includes('start')
						? 'Запускаем…'
						: 'Останавливаем…'
				})
			})
	}

	function setupConfirmationForms() {
		document.querySelectorAll('form[data-confirm]').forEach(form => {
			form.addEventListener('submit', event => {
				if (!window.confirm(form.getAttribute('data-confirm'))) {
					event.preventDefault()
				}
			})
		})
	}

	function setupMobileMenu() {
		const menu = document.querySelector('.mobile-menu')
		if (!menu) return

		document.addEventListener('click', event => {
			if (!menu.contains(event.target)) menu.open = false
		})
		document.addEventListener('keydown', event => {
			if (event.key === 'Escape') menu.open = false
		})
	}

	function initializeDashboardCharts() {
		const usersCanvas = document.getElementById('newUsersChart')
		if (!usersCanvas || typeof CHART_DATA === 'undefined' || typeof Chart === 'undefined') return

		const makeData = (data, label, color) => {
			const labels = []
			const values = []
			const today = new Date()

			for (let offset = 29; offset >= 0; offset -= 1) {
				const date = new Date(today)
				date.setDate(today.getDate() - offset)
				const year = date.getFullYear()
				const month = String(date.getMonth() + 1).padStart(2, '0')
				const day = String(date.getDate()).padStart(2, '0')
				labels.push(`${day}.${month}`)
				values.push(data[`${year}-${month}-${day}`] || 0)
			}

			return {
				labels,
				datasets: [
					{
						label,
						data: values,
						borderColor: color,
						backgroundColor: `${color}1a`,
						borderWidth: 2,
						pointRadius: 1.5,
						pointHoverRadius: 4,
						pointBackgroundColor: color,
						fill: true,
						tension: 0.34,
					},
				],
			}
		}

		const createChart = (canvas, data, color) =>
			new Chart(canvas, {
				type: 'line',
				data: makeData(data, '', color),
				options: {
					responsive: true,
					maintainAspectRatio: false,
					interaction: { intersect: false, mode: 'index' },
					plugins: {
						legend: { display: false },
						tooltip: {
							backgroundColor: '#172338',
							padding: 9,
							displayColors: false,
							titleFont: { size: 10 },
							bodyFont: { size: 10 },
						},
					},
					scales: {
						x: {
							grid: { display: false },
							border: { display: false },
							ticks: {
								color: '#8995a5',
								font: { size: 9 },
								maxTicksLimit: window.innerWidth <= 520 ? 5 : 8,
								maxRotation: 0,
							},
						},
						y: {
							beginAtZero: true,
							border: { display: false },
							grid: { color: '#edf1f6', drawTicks: false },
							ticks: {
								color: '#8995a5',
								font: { size: 9 },
								precision: 0,
								padding: 7,
							},
						},
					},
				},
			})

		createChart(usersCanvas, CHART_DATA.users || {}, '#4d7fe0')
		const keysCanvas = document.getElementById('newKeysChart')
		if (keysCanvas) createChart(keysCanvas, CHART_DATA.keys || {}, '#19a58c')
	}

	initializePasswordToggles()
	setupBotControlForms()
	setupConfirmationForms()
	setupMobileMenu()
	initializeDashboardCharts()
})
