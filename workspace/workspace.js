import { keys, providers, requests, routes } from './sample-data.js'

const content = document.querySelector('#content')
const inspector = document.querySelector('#inspector')
const navLinks = document.querySelectorAll('.workspace-shortcuts a, .rail-link')
const latest = requests[0]
const number = new Intl.NumberFormat('en-AU')

const button = (label, href, tone = 'subtle') =>
  `<a class="button button-${tone}" href="${href}">${label}</a>`
const badge = (label, tone = 'neutral', dot = false) =>
  `<span class="badge badge-${tone}${dot ? ' badge-dot' : ''}">${label}</span>`
const providerStatus = ({ status }) => badge(status, status === 'Degraded' ? 'warn' : 'ok', true)
const statusBadge = status => badge(status, status === 200 ? 'ok' : 'warn')
const milliseconds = value => `${number.format(value)} ms`
const traceHref = request => `#trace/${request.id}`
const logsHref = route => `#requests?route=${route.id}`
const isFallback = request => request === latest

function pageHeading (title, description, action = '') {
  return `<header class="split page-heading">
    <div><h1>${title}</h1><p class="muted">${description}</p></div>${action}
  </header>`
}

function cardHeading (title, description, action = '') {
  return `<header class="split card-heading">
    <div><h2>${title}</h2><p class="muted">${description}</p></div>${action}
  </header>`
}

function fields (entries) {
  return `<dl class="fields">${entries.map(([label, value]) => `<div><dt>${label}</dt><dd>${value}</dd></div>`).join('')}</dl>`
}

function context (title, body) {
  return `<h2 class="inspector-title" id="inspector-title">${title}</h2>${body}`
}

function chart () {
  const heights = [45, 40, 36, 30, 33, 37, 46, 52, 62, 82, 71, 88, 79, 96, 86, 99, 88, 93, 105, 98, 80, 69, 66, 57]
  return `<figure class="panel chart" aria-labelledby="volume-title">
    <figcaption><h2 id="volume-title">Request volume</h2><p class="muted">Hourly traffic across all routes</p></figcaption>
    <p class="sr-only">Sample traffic rose overnight and peaked around 07:00 at about 1,400 requests.</p>
    <div class="chart-main" aria-hidden="true">
      <div class="chart-axis mono"><span>1.4k</span><span>700</span><span>0</span></div>
      <div class="chart-bars">${heights.map((height, index) =>
        `<span class="${index === 18 ? 'peak' : ''}" style="height:${height}px"></span>`).join('')}</div>
    </div>
    <div class="chart-times mono" aria-hidden="true">
      <span>13:00</span><span>19:00</span><span>01:00</span><span>07:00</span><span>Now</span>
    </div>
  </figure>`
}

function overview () {
  const metrics = [
    ['Requests', '18,420', '↑ 12%'],
    ['Success rate', '99.3%', '↑ 0.4 pp'],
    ['p95 latency', '842 ms', '↓ 38 ms'],
    ['Spend', '$18.42', '↑ $1.24']
  ]
  return {
    main: `
      ${pageHeading('Overview', 'Monitor routing, reliability and spend in your production gateway.', badge('Last 24 hours'))}
      <dl class="metrics" aria-label="Gateway metrics">${metrics.map(([label, value, delta]) => `
        <div class="metric"><dt>${label}</dt><dd class="metric-value mono">${value}</dd>
        <dd>${delta} vs previous 24h</dd></div>`).join('')}
      </dl>
      ${chart()}
      <section class="panel recent-panel">
        ${cardHeading('Recent requests', 'Latest traffic through the gateway', button('Request logs', '#requests'))}
        <ul class="recent">${requests.slice(0, 3).map(request => `
          <li><a class="recent-row${isFallback(request) ? ' highlighted' : ''}" href="${traceHref(request)}" aria-label="Open trace ${request.id} for ${request.route.name}">
            <time class="mono muted">${request.time}</time>
            <span class="stack"><strong>${request.route.name}</strong><span class="muted">${request.model}</span></span>
            ${statusBadge(request.status)}<span class="mono muted">${milliseconds(request.latency)}</span>
            <span class="row-arrow" aria-hidden="true">›</span>
          </a></li>`).join('')}</ul>
      </section>`,
    side: context('Gateway health', `
      ${badge('1 provider degraded', 'warn', true)}
      <p class="muted">OpenAI rate limits triggered a fallback on the support route.</p>
      <div class="context-section">
        <h3>Providers</h3>
        <ul class="providers-list">${providers.map(provider => `
          <li class="split"><span>${provider.name}</span>${providerStatus(provider)}</li>`).join('')}
        </ul>
        ${button('All providers', '#providers')}
      </div>`)
  }
}

function routing (params) {
  const selected = routes.find(route => route.id === params.get('rule')) ?? routes[0]
  return {
    main: `
      ${pageHeading('Routing', 'Traffic matches the first enabled rule, in priority order.', badge('3 rules'))}
      ${routes.map((route, index) => `
        <section class="panel route-card">
          <div class="split">
            <div class="route-heading"><span class="mono priority">0${index + 1}</span>
              <div><h2>${route.name}</h2><p class="muted">${route.match}</p></div>
            </div>${badge('Enabled', 'ok', true)}
          </div>
          ${route.fallback
            ? `<div class="routing-chain">
                <div class="tile"><span class="muted">Primary</span><h3>${route.model}</h3><span>${route.provider}</span></div>
                <span class="chain-arrow muted" aria-hidden="true">→</span>
                <div class="tile"><span class="accent-text">On 429 or timeout</span><h3>${route.fallback.model}</h3><span>${route.fallback.provider}</span></div>
              </div>
              <footer class="split context-section"><p class="muted">${route.requests} requests matched in the last 24 hours.</p>${button('Request logs', logsHref(route))}</footer>`
            : `<p class="model-summary"><code class="muted">${route.model}</code><span>${route.provider}</span></p>`}
        </section>`).join('')}`,
    side: context('Route context', `
      ${badge(`Rule 0${routes.indexOf(selected) + 1}`, 'accent')}
      <h3>${selected.name}</h3>
      <p class="muted">${selected.match}</p>
      ${fields([['Primary', selected.model], ['Fallback', selected.fallback?.model ?? 'None']])}
      ${button('Request logs', logsHref(selected))}`)
  }
}

function select (label, name, options, value) {
  return `<label class="filter"><span class="sr-only">${label}</span>
    <select name="${name}">${options.map(([id, title]) =>
      `<option value="${id}"${id === value ? ' selected' : ''}>${title}</option>`).join('')}</select>
  </label>`
}

function logs (params) {
  const routeId = routes.find(route => route.id === params.get('route'))?.id ?? ''
  const statuses = [['', 'All statuses'], ['200', '200 OK'], ['429', '429 Rate limited']]
  const status = statuses.find(([value]) => value === params.get('status'))?.[0] ?? ''
  const visible = requests.filter(request =>
    (!routeId || request.route.id === routeId) && (!status || String(request.status) === status))
  const selected = visible.find(request => request.id === params.get('selected')) ?? visible[0]
  const latestVisible = visible[0]

  return {
    main: `
      ${pageHeading('Request logs', 'Follow a request from route selection to provider response.',
        latestVisible ? button('Latest trace', traceHref(latestVisible)) : '')}
      <section class="panel logs-panel" aria-label="Recent requests">
        <form class="split log-filters" aria-label="Request filters" id="request-filters">
          <div class="filter-group">
            ${select('Route', 'route', [['', 'All routes'], ...routes.map(route => [route.id, route.name])], routeId)}
            ${select('Status', 'status', statuses, status)}
          </div><span class="muted">Last 24 hours</span>
        </form>
        <div class="table-scroll" tabindex="0" role="region" aria-label="Requests table">
          <table>
            <thead><tr><th>UTC time</th><th>Request ID</th><th>Route</th><th>Model</th><th>Status</th><th>Latency</th><th>Cost</th></tr></thead>
            <tbody>${visible.map(request => `
              <tr class="request-row${request === selected ? ' highlighted' : ''}">
                <td class="mono muted">${request.time}</td>
                <td><a class="trace-link mono" href="${traceHref(request)}" aria-label="Open trace ${request.id}">${request.id}</a></td>
                <td>${request.route.name}</td><td class="muted">${request.model}</td>
                <td>${statusBadge(request.status)}</td><td class="mono muted">${milliseconds(request.latency)}</td><td class="mono muted">${request.cost}</td>
              </tr>`).join('') || '<tr><td colspan="7">No requests match these filters.</td></tr>'}
            </tbody>
          </table>
        </div>
        <p class="table-caption">${visible.length} recent ${visible.length === 1 ? 'request' : 'requests'} · Sample data</p>
      </section>`,
    side: context('Selected request', selected
      ? `${requestOutcome(selected)}
        <code>${selected.id}</code>
        <p class="muted">${requestDescription(selected)}</p>
        ${fields([['Route', selected.route.name], ['End-to-end latency', `<code>${milliseconds(selected.latency)}</code>`]])}
        ${button('Open full trace', traceHref(selected), 'primary')}`
      : '<p class="muted">Change the filters to see matching requests.</p>')
  }
}

function requestOutcome (request) {
  if (isFallback(request)) return badge('Fallback succeeded', 'ok', true)
  if (request.status === 429) return badge('Rate limited', 'warn', true)
  return badge('Completed', 'ok', true)
}

function requestDescription (request) {
  if (isFallback(request)) return 'The gateway returned a Google response after OpenAI was rate limited.'
  if (request.status === 429) return 'The provider returned a rate-limit response.'
  return `The gateway returned a response from ${request.provider}.`
}

function trace (request) {
  const isEmbedding = request.route.id === 'search'
  const attempts = []
  if (isFallback(request)) {
    attempts.push({ provider: 'OpenAI', model: 'GPT-4o mini', status: 429, latency: 242 })
  }
  attempts.push({ ...request, latency: request.latency - (attempts[0]?.latency ?? 0) })
  const routeHref = `#routing?rule=${request.route.id}`
  const description = isFallback(request) ? 'Inspect why the gateway fell back to Google.' : 'Inspect provider attempts for this request.'
  return {
    main: `
      ${pageHeading('Request trace', description, button('Back to logs', `#requests?selected=${request.id}`))}
      <section class="panel" aria-label="Request summary">
        <div class="split card-heading">
          <div class="stack"><code>${request.id}</code><span class="muted">${request.time} UTC · POST ${isEmbedding ? '/v1/embeddings' : '/v1/chat/completions'}</span></div>
          ${requestOutcome(request)}
        </div>
        <dl class="trace-summary">
          ${[['Route', request.route.name], ['Status', request.status === 200 ? '200 OK' : '429 Rate limited'],
            ['End-to-end', milliseconds(request.latency)], ['Cost', request.cost]].map(([label, value]) =>
            `<div class="tile"><dt>${label}</dt><dd>${value}</dd></div>`).join('')}
        </dl>
      </section>
      <section class="panel">
        ${cardHeading('Provider attempts', 'Provider calls for the active routing rule.', button('Routing rule', routeHref, 'outline'))}
        <ol class="attempts">${attempts.map((attempt, index) => `
          <li class="tile attempt">
            <span class="attempt-number mono">0${index + 1}</span>
            <span class="stack"><strong>${attempt.provider}</strong><span class="muted">${attempt.model}</span></span>
            <span class="attempt-result muted">${attempt.status === 429 ? 'Rate limit exceeded' : 'Response returned'}</span>
            <code class="muted">${milliseconds(attempt.latency)}</code>${statusBadge(attempt.status)}
          </li>`).join('')}</ol>
      </section>
      ${request.route.id === 'support'
? `<section class="panel">
        <h2>Request metadata</h2>
        <div class="split metadata"><code class="muted">x-workload support</code>${isFallback(request) ? '<code>4,206 tokens</code>' : ''}</div>
      </section>`
: ''}
    `,
    side: context('Request context', `
      ${requestOutcome(request)}<p class="muted">${requestDescription(request)}</p>
      ${fields([['Attempts', `${attempts.length} provider ${attempts.length === 1 ? 'call' : 'calls'}`],
        ['Result', `${request.status} ${request.status === 200 ? 'OK' : 'Rate limited'} · ${request.provider}`]])}
      ${button('View route', routeHref)}`)
  }
}

function providerView () {
  return {
    main: `
      ${pageHeading('Providers', 'Monitor upstream availability and recent traffic.',
        `<div class="badge-group">${badge('3 operational', 'ok', true)}${badge('1 degraded', 'warn', true)}</div>`)}
      <div class="provider-grid">${providers.map(provider => `
        <section class="panel provider-card">
          <header class="split"><h2>${provider.name}</h2>${providerStatus(provider)}</header>
          <div class="tile split"><div><h3>${provider.models}</h3><p class="muted">Last 24 hours</p></div>
            <code class="muted">${provider.requests} requests</code>
          </div>
          ${provider.status === 'Degraded'
            ? `<p class="muted">Rate limits triggered provider fallback.</p>${button('View affected request', traceHref(latest), 'outline')}`
            : '<p class="muted">Traffic is routing normally.</p>'}
        </section>`).join('')}</div>`,
    side: context('Provider status', `
      ${providerStatus(providers[0])}<h3>OpenAI</h3>
      <p class="muted">This provider returned a rate-limit response to the support route.</p>
      ${fields([['Requests in last 24h', providers[0].requests], ['Last affected request', `<code>${latest.id}</code>`]])}
      ${button('Open trace', traceHref(latest))}`)
  }
}

function apiKeys () {
  return {
    main: `
      ${pageHeading('API keys', 'Review production credentials, route access and budgets.', badge('3 active', 'ok', true))}
      <section class="panel">
        ${cardHeading('API keys', 'Monthly budget usage per key', button('Request logs', '#requests', 'outline'))}
        <div class="table-scroll" tabindex="0" role="region" aria-label="API keys table">
          <table class="key-table">
            <thead><tr><th>Name</th><th>Allowed route</th><th>Spend / limit</th><th>Last used</th><th>Status</th></tr></thead>
            <tbody>${keys.map(key => `
              <tr><td><span class="stack"><strong>${key.name}</strong><code class="muted">${key.masked}</code></span></td>
                <td>${key.route.name}</td><td><code class="muted">${key.spend} / ${key.budget}</code></td>
                <td class="muted">${key.used}</td><td>${badge('Active', 'ok', true)}</td>
              </tr>`).join('')}</tbody>
          </table>
        </div>
      </section>`,
    side: context('Budget summary', `
      <h3>$56.42 spent</h3>
      <p class="muted">Of the combined $120 monthly budget for these virtual keys.</p>
      ${fields([['Highest spend', keys[0].name], ['Spend / limit', `<code>${keys[0].spend} / ${keys[0].budget}</code>`]])}
      ${button('Review requests', '#requests')}`)
  }
}

function setting (label, description, value) {
  return `<div class="split setting"><dt><strong>${label}</strong><span class="muted">${description}</span></dt><dd>${value}</dd></div>`
}

function settings () {
  return {
    main: `
      ${pageHeading('Settings', 'Review workspace defaults for the production gateway.')}
      <section class="panel settings-panel">
        ${cardHeading('Workspace', 'Organisation and deployment details')}
        <dl>
          ${setting('Workspace name', 'Shown in the workspace switcher', 'EchoHello')}
          ${setting('Environment', 'Used to group traffic and API keys', badge('Production', 'ok', true))}
          ${setting('Default timezone', 'Used throughout the request log', '<code class="muted">UTC</code>')}
        </dl>
      </section>
      <section class="panel settings-panel">
        ${cardHeading('Request data', 'Defaults for logs and request traces', button('Request logs', '#requests', 'outline'))}
        <dl>
          ${setting('Request log retention', 'Gateway events and provider timings', '14 days')}
          ${setting('Prompt and response bodies', 'Payload storage for this environment', badge('Disabled'))}
        </dl>
      </section>`,
    side: context('Workspace context', `
      ${badge('Production', 'ok', true)}<h3>EchoHello</h3>
      <p class="muted">Workspace defaults apply to production routes and requests.</p>
      ${fields([['Request log retention', '<code>14 days</code>']])}${button('Review API keys', '#keys')}`)
  }
}

const screens = {
  overview,
  routing,
  requests: logs,
  providers: providerView,
  keys: apiKeys,
  settings
}

function showPage (moveFocus = false) {
  const [path, query] = location.hash.slice(1).split('?')
  const [page, requestId] = path.split('/')
  const request = page === 'trace' ? requests.find(item => item.id === requestId) : undefined
  const active = request ? 'requests' : Object.hasOwn(screens, page) ? page : 'overview'
  const screen = request ? trace(request) : screens[active](new URLSearchParams(query))

  content.innerHTML = screen.main
  inspector.innerHTML = screen.side
  document.title = `${content.querySelector('h1').textContent} · OpenGateway`
  for (const link of navLinks) {
    if (link.hash === `#${active}`) link.setAttribute('aria-current', 'page')
    else link.removeAttribute('aria-current')
  }
  if (moveFocus) {
    content.focus({ preventScroll: true })
    window.scrollTo(0, 0)
  }
}

document.querySelector('.skip-link').addEventListener('click', event => {
  event.preventDefault()
  content.focus()
})

content.addEventListener('change', event => {
  const form = event.target.form
  if (form?.id !== 'request-filters') return

  const name = event.target.name
  const params = new URLSearchParams()
  for (const [field, value] of new FormData(form)) {
    if (value) params.set(field, value)
  }
  const query = params.toString()
  const url = query ? `#requests?${query}` : '#requests'
  if (url !== location.hash) history.pushState(null, '', url)
  showPage()
  content.querySelector(`select[name="${name}"]`).focus({ preventScroll: true })
})

window.addEventListener('hashchange', () => showPage(true))
showPage()
