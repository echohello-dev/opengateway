export const routes = [
  {
    id: 'support',
    name: 'Support summaries',
    match: 'Match x-workload = support',
    provider: 'OpenAI',
    model: 'GPT-4o mini',
    fallback: { provider: 'Google', model: 'Gemini 2.0 Flash' },
    requests: '7,904'
  },
  {
    id: 'search',
    name: 'Search embeddings',
    match: 'Match /v1/embeddings',
    provider: 'OpenAI',
    model: 'text-embedding-3-small'
  },
  {
    id: 'chat',
    name: 'Default chat',
    match: 'Match all remaining chat completions',
    provider: 'OpenAI',
    model: 'GPT-4o mini'
  }
]

export const providers = [
  { name: 'OpenAI', models: 'GPT-4o mini, GPT-4o', requests: '7,810', status: 'Degraded' },
  { name: 'Google', models: 'Gemini 2.0 Flash', requests: '5,921', status: 'Operational' },
  { name: 'Anthropic', models: 'Claude 3.5 Haiku', requests: '3,280', status: 'Operational' },
  { name: 'AWS Bedrock', models: 'Claude 3.5 Sonnet', requests: '1,409', status: 'Operational' }
]

export const requests = [
  ['09', '12:48:21', 'support', 'Gemini 2.0 Flash', 'Google', 200, 1136, '$0.0014'],
  ['08', '12:47:53', 'search', 'text-embedding-3-small', 'OpenAI', 200, 164, '$0.0002'],
  ['07', '12:47:40', 'chat', 'GPT-4o mini', 'OpenAI', 200, 392, '$0.0008'],
  ['06', '12:46:05', 'support', 'GPT-4o mini', 'OpenAI', 429, 242, '$0.0000'],
  ['05', '12:45:16', 'chat', 'Claude 3.5 Haiku', 'Anthropic', 200, 514, '$0.0021'],
  ['04', '12:44:02', 'chat', 'GPT-4o mini', 'OpenAI', 200, 328, '$0.0007'],
  ['03', '12:42:44', 'support', 'Gemini 2.0 Flash', 'Google', 200, 903, '$0.0015'],
  ['02', '12:41:39', 'chat', 'GPT-4o mini', 'OpenAI', 200, 285, '$0.0006']
].map(([suffix, time, routeId, model, provider, status, latency, cost]) => ({
  id: `req_7f3a${suffix}`,
  time,
  route: routes.find(route => route.id === routeId),
  model,
  provider,
  status,
  latency,
  cost
}))

export const keys = [
  { name: 'support-service', masked: 'og_live_…Q19C', route: routes[0], spend: '$32.26', budget: '$60', used: '2 min ago' },
  { name: 'search-indexer', masked: 'og_live_…2073', route: routes[1], spend: '$8.02', budget: '$20', used: '3 min ago' },
  { name: 'chat-service', masked: 'og_live_…81ZW', route: routes[2], spend: '$16.14', budget: '$40', used: '5 min ago' }
]
