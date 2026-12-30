# Hosted chat providers

Both servers use the same [registry](../opengateway/providers/registry.py). Configure a key and an exact model route in the gateway environment. Replace the placeholders with values from the provider account.

```dotenv
HOSTED_PROVIDERS='{"groq":{"api_key":"REPLACE_ME"}}'
ROUTES_JSON='[{"model":"llama-3.3-70b-versatile","primary":"groq"}]'
```

Send the same model ID to `POST /v1/chat/completions`. The gateway forwards it unchanged, including any organisation prefix. Use `stream: true` for SSE. A fallback must accept the same ID and request options. Configure pricing separately in [routing rules](configuration.md#routing-table). Existing prefix routes and standalone OpenAI settings still apply.

For a regional override or another hosted service, set a trusted HTTPS API root. The gateway sends the configured bearer key to that host and appends `/chat/completions`. Keep secrets out of source control and restart after changes.

```dotenv
HOSTED_PROVIDERS='{"groq":{"api_key":"KEY_A","base_url":"https://proxy.example.org/openai/v1"},"hosted_team":{"api_key":"KEY_B","base_url":"https://tenant.example.org/v1"}}'
ROUTES_JSON='[{"model":"org/model","primary":"hosted_team","fallback":"groq"}]'
```

Custom IDs start with `hosted_` and require a base URL. A missing primary key returns 503 before streaming. Check model access, region and key scope for upstream 401 or 403 responses. Native authentication, token refresh and provider-specific payload translations require separate adapters.

## Default endpoints

Each ID links to provider documentation. Defaults select one service or region, including DashScope international, BytePlus Singapore, OVHcloud AI Routers in GRA, Volcano Engine Ark in Beijing, Tencent TokenHub in Singapore and QwenCloud in Singapore. Confirm residency and terms of use before use: some providers limit use to research, their own clients or non-resale. Tests exercise the shared Chat Completions contract offline. Model availability, tools, sampling options and SSE support vary.

[Provider verification](provider-verification.md) records auth, request, streaming and limitation notes for the rows checked against official pages. The gateway forwards the request body unchanged but not client headers, so providers that need extra headers are not registered.

| Route ID and reference | API root |
|---|---|
| [`abliteration`](https://docs.abliteration.ai/api/openai-compatibility) | `https://api.abliteration.ai/v1` |
| [`aiml`](https://docs.aimlapi.com/capabilities/models-comparsion) | `https://api.aimlapi.com/v1` |
| [`apertis`](https://docs.apertis.ai/api/) | `https://api.apertis.ai/v1` |
| [`baseten`](https://docs.baseten.co/reference/inference-api/chat-completions) | `https://inference.baseten.co/v1` |
| [`boundless`](https://inference.boundless.network/docs/sdk-openai) | `https://api.inference.boundless.network/v1` |
| [`byteplus`](https://docs.byteplus.com/en/docs/ModelArk/deepseek-v4-1-flash) | `https://ark.ap-southeast.bytepluses.com/api/v3` |
| [`bytez`](https://docs.bytez.com/http-reference/examples/openai-compliant/chatCompletionsExample) | `https://api.bytez.com/models/v2/openai/v1` |
| [`cerebras`](https://inference-docs.cerebras.ai/api-reference/authentication) | `https://api.cerebras.ai/v1` |
| [`chutes`](https://chutes.ai/agents/connect/) | `https://llm.chutes.ai/v1` |
| [`clf`](https://clfaigateway.dev/docs) | `https://api.clfaigateway.dev/v1` |
| [`cohere`](https://docs.cohere.com/docs/compatibility-api) | `https://api.cohere.ai/compatibility/v1` |
| [`cometapi`](https://apidoc.cometapi.com/guides/change-base-url-to-cometapi) | `https://api.cometapi.com/v1` |
| [`compactifai`](https://docs.compactif.ai/api_reference/) | `https://api.compactif.ai/v1` |
| [`coralbricks`](https://www.coralbricks.ai/docs/getting-started) | `https://inference.coralbricks.ai/v1` |
| [`coreweave`](https://docs.coreweave.com/products/inference/serverless/api-reference) | `https://api.inference.wandb.ai/v1` |
| [`crusoe`](https://support.crusoecloud.com/hc/en-us/articles/56524456657947-LLM-Capabilities-Image-Text-Browser-Control-in-MI) | `https://api.inference.crusoecloud.com/v1` |
| [`cysuo`](https://cysuo.com/en/docs/api-reference/guide) | `https://api.cysuo.com/v1` |
| [`dashscope`](https://www.alibabacloud.com/help/en/model-studio/base-url) | `https://dashscope-intl.aliyuncs.com/compatible-mode/v1` |
| [`deepinfra`](https://docs.deepinfra.com/chat/overview) | `https://api.deepinfra.com/v1/openai` |
| [`deepseek`](https://api-docs.deepseek.com/) | `https://api.deepseek.com` |
| [`digitalocean`](https://docs.digitalocean.com/products/inference/reference/api/agent-inference/) | `https://inference.do-ai.run/v1` |
| [`edenai`](https://www.edenai.co/docs/v3/llms/chat-completions) | `https://api.edenai.run/v3` |
| [`elorian`](https://platform.elorian.ai/docs) | `https://api.elorian.ai/v1` |
| [`empiriolabs`](https://docs.empiriolabs.ai/getting-started) | `https://api.empiriolabs.ai/v1` |
| [`featherless`](https://featherless.ai/docs/quickstart-guide) | `https://api.featherless.ai/v1` |
| [`fireworks`](https://docs.fireworks.ai/tools-sdks/openai-compatibility) | `https://api.fireworks.ai/inference/v1` |
| [`friendli`](https://learn.friendli.ai/articles/2289276183-q8-2-i-get-a-404-on-v1-chat-completions) | `https://api.friendli.ai/serverless/v1` |
| [`gemini`](https://ai.google.dev/gemini-api/docs/openai) | `https://generativelanguage.googleapis.com/v1beta/openai` |
| [`gmi`](https://docs.gmicloud.ai/quickstart) | `https://api.gmi-serving.com/v1` |
| [`groq`](https://console.groq.com/docs/openai) | `https://api.groq.com/openai/v1` |
| [`helicone`](https://docs.helicone.ai/getting-started/quick-start) | `https://ai-gateway.helicone.ai` |
| [`hostinger`](https://docs.hostinger.com/ai-router/router-api) | `https://router.hostinger.com/v1` |
| [`huggingface`](https://huggingface.co/docs/inference-providers/index) | `https://router.huggingface.co/v1` |
| [`hyperbolic`](https://www.hyperbolic.ai/docs/inference/overview) | `https://api.hyperbolic.ai/inference/v1` |
| [`inception`](https://docs.inceptionlabs.ai/get-started) | `https://api.inceptionlabs.ai/v1` |
| [`inference`](https://docs.inference.net/cli/deployment) | `https://api.inference.net/v1` |
| [`inferenceapis`](https://inferenceapis.com/docs) | `https://api.inferenceapis.com/v1` |
| [`interfaze`](https://interfaze.ai/docs/api/chat-completion) | `https://api.interfaze.ai/v1` |
| [`ionet`](https://io.net/docs/reference/ai-models/get-started-with-io-intelligence-api) | `https://api.intelligence.io.solutions/api/v1` |
| [`kimchi`](https://docs.kimchi.dev/docs/inference-quickstart) | `https://llm.kimchi.dev/openai/v1` |
| [`liquid`](https://docs.liquid.ai/api/quickstart) | `https://api.liquid.ai/openai/v1` |
| [`longcat`](https://longcat.com/platform/docs/api/chat) | `https://api.longcat.chat/openai/v1` |
| [`lyceum`](https://docs.lyceum.technology/docs/inference/serverless) | `https://api.lyceum.technology/openai/v1` |
| [`meta`](https://dev.meta.ai/docs/api-reference) | `https://api.meta.ai/v1` |
| [`minimax`](https://platform.minimax.io/docs/guides/text-generation) | `https://api.minimax.io/v1` |
| [`mistral`](https://docs.mistral.ai/inference/conversations/chat-completion) | `https://api.mistral.ai/v1` |
| [`moonshot`](https://platform.moonshot.ai/docs/guide/start-using-kimi-api) | `https://api.moonshot.ai/v1` |
| [`morph`](https://docs.morphllm.com/general-inference) | `https://api.morphllm.com/v1` |
| [`nadir`](https://getnadir.com/docs/quickstart/) | `https://api.getnadir.com/v1` |
| [`nanogpt`](https://nano-gpt.com/blog/blog-typingmind-api) | `https://nano-gpt.com/api/v1` |
| [`nebius`](https://docs.tokenfactory.nebius.com/quickstart) | `https://api.tokenfactory.nebius.com/v1` |
| [`neosantara`](https://docs.neosantara.xyz/en/gateway/chat-completions) | `https://api.neosantara.xyz/v1` |
| [`novita`](https://blogs.novita.ai/typingmind-novita-ai-integration/) | `https://api.novita.ai/openai/v1` |
| [`nscale`](https://docs.nscale.com/docs/use-cases/chat) | `https://inference.api.nscale.com/v1` |
| [`nvidia`](https://docs.api.nvidia.com/nim/reference/openai-gpt-oss-20b-infer) | `https://integrate.api.nvidia.com/v1` |
| [`oathbreaker`](https://oathbreaker.ai/llms.txt) | `https://oathbreaker.ai/v1` |
| [`opencode`](https://opencode.ai/docs/console/gateways.md) | `https://opencode.ai/inference/openai/v1` |
| [`openinfer`](https://console.openinfer.ai/docs/inference-apis/openai-compatibility/chat-completions) | `https://api.openinfer.ai/v1` |
| [`openrouter`](https://www.openrouter.ai/docs/api/api-reference/chat/create-a-chat-completion) | `https://openrouter.ai/api/v1` |
| [`ovh`](https://docs.ovhcloud.com/en/guides/public-cloud/ai-machine-learning/ai-routers-getting-started) | `https://ai-routers.eu-west-gra.ai.cloud.ovh.net/v1` |
| [`parasail`](https://docs.parasail.io/parasail-docs/api-reference/chat-completions) | `https://api.parasail.io/v1` |
| [`particle`](https://docs.particle.ai/) | `https://api.particle.ai/v1` |
| [`pipeshift`](https://github.com/pipeshift-org/ai-sdk-provider) | `https://api.pipeshift.com/api/v0` |
| [`pirislabs`](https://pirislabs.io/ai-endpoint) | `https://api.pirislabs.io/v1` |
| [`poe`](https://creator.poe.com/docs/external-applications/openai-compatible-api) | `https://api.poe.com/v1` |
| [`prism`](https://docs.prisminference.com/quickstart) | `https://api.prisminference.com/v1` |
| [`publicai`](https://platform.publicai.co/docs) | `https://api.publicai.co/v1` |
| [`qwencloud`](https://docs.qwencloud.com/api-reference/chat/openai-chat) | `https://ap-southeast-1.maas.qwencloudapi.com/compatible-mode/v1` |
| [`reflection`](https://developers.reflection.ai/openai-compatibility) | `https://api.reflection.ai/openai/v1` |
| [`refuseless`](https://docs.refuseless.com/introduction) | `https://api.refuseless.com/v1` |
| [`reka`](https://docs.reka.ai/chat/overview.md) | `https://api.reka.ai/v1` |
| [`relace`](https://docs.relace.ai/docs/open-models/quickstart) | `https://models.relace.ai/v1` |
| [`resetdata`](https://docs.resetdata.ai/get-started/authentication/) | `https://api.resetdata.ai/api/v1` |
| [`sail`](https://docs.sailresearch.com/quickstart) | `https://api.sailresearch.com/v1` |
| [`sakana`](https://console.sakana.ai/models?model=sakana-namazu) | `https://api.sakana.ai/v1` |
| [`sambanova`](https://docs.sambanova.ai/docs/api-reference/chat-completions/create-chat-based-completion) | `https://api.sambanova.ai/v1` |
| [`sarvam`](https://docs.sarvam.ai/api-reference/authentication) | `https://api.sarvam.ai/v1` |
| [`scaleway`](https://www.scaleway.com/en/docs/generative-apis/api-cli/using-chat-api/) | `https://api.scaleway.ai/v1` |
| [`scx`](https://platform.scx.ai/docs/guides/endpoints-and-limits) | `https://api.scx.ai/v1` |
| [`siliconflow`](https://docs.siliconflow.com/en/usercases/how-to-use-sillytavern-with-siliconflow-apis) | `https://api.siliconflow.com/v1` |
| [`stepfun`](https://platform.stepfun.ai/cookbook/step-5-vision-structured) | `https://api.stepfun.ai/v1` |
| [`streamlake`](https://www.streamlake.ai/document/DOC/mj9z6fh8lxn87i86jrp) | `https://vanchin.streamlake.ai/api/gateway/v1/endpoints` |
| [`subconscious`](https://docs.subconscious.dev/api-reference/chat-completions) | `https://api.subconscious.dev/v1` |
| [`subq`](https://docs.subq.ai/endpoints/chat-completions-api) | `https://api.subq.ai/v1` |
| [`synthetic`](https://dev.synthetic.new/docs/api/overview) | `https://api.synthetic.new/v1` |
| [`tencent`](https://www.tencentcloud.com/document/product/1300/78939) | `https://tokenhub-intl.tencentcloudmaas.com/v1` |
| [`tensormesh`](https://inference.docs.tensormesh.ai/account-and-api-keys) | `https://serverless.tensormesh.ai/v1` |
| [`thinking_machines`](https://tinker-docs.thinkingmachines.ai/tinker/serving/quickstart/) | `https://serving.thinkingmachines.dev/prod/oai/api/v1` |
| [`together`](https://docs.together.ai/docs/inference/sdk-integrations) | `https://api.together.ai/v1` |
| [`upstage`](https://console.upstage.ai/api/chat) | `https://api.upstage.ai/v1` |
| [`vercel`](https://vercel.com/docs/ai-gateway) | `https://ai-gateway.vercel.sh/v1` |
| [`volcengine`](https://docs.volcengine.com/docs/ark/base-url-and-authentication?lang=zh) | `https://ark.cn-beijing.volces.com/api/v3` |
| [`wafer`](https://docs.wafer.ai/serverless) | `https://pass.wafer.ai/v1` |
| [`wally`](https://docs.runanywhere.ai/wally-cloud/api) | `https://inference.runanywhere.ai/v1` |
| [`xai`](https://docs.x.ai/developers/rest-api-reference/inference/chat) | `https://api.x.ai/v1` |
| [`xiaomi`](https://mimo.mi.com/llms-full.txt) | `https://api.xiaomimimo.com/v1` |
| [`zai`](https://docs.z.ai/guides/overview/quick-start) | `https://api.z.ai/api/paas/v4` |
| [`zerogpu`](https://docs.zerogpu.ai/api-reference/models/gpt-oss-20b) | `https://api.herogpu.com/v1` |

## Public catalogue crosswalk

Snapshot on 29 December 2026 from [T - TrueFoundry](https://www.truefoundry.com/docs/ai-gateway/supported-providers), [B - Bifrost](https://docs.getbifrost.ai/providers/supported-providers/overview), [V - Vercel AI Gateway](https://vercel.com/ai-gateway/models/providers), [C - Cloudflare AI Gateway](https://developers.cloudflare.com/ai-gateway/usage/providers/), [L - LiteLLM](https://docs.litellm.ai/docs/providers). Only public names were used for discovery. The 230 rows group common spelling and service aliases, including Google AI Studio under Gemini. Some directories also name frameworks, custom endpoints and product variants. A listing indicates discovery only.

Route IDs identify configured integrations. The other labels are gaps, explained in [provider verification](provider-verification.md#outcomes). Custom root, Needs adapter, Not chat completions, Local runtime, No public API and Unverified come from official pages read on 30 December 2026. Native / account covers credentials, tenant routing or API translation. Speech, media and retrieval / agents need separate operations. Local server is a named adapter configured through [`LOCAL_SERVERS`](local-models.md), and `anthropic` is the [native Messages adapter](providers/anthropic.md). Separate work covers the remaining local runtimes. Those last labels are first backlog triage, not a capability assessment.

| Public name | Catalogues | Route or follow-up |
|---|---|---|
| Abliteration | L | `abliteration` |
| AI/ML API | L | `aiml` |
| AI21 | T L | No public API |
| Aleph Alpha | L | Custom root (`hosted_*`) |
| Alibaba Cloud | V | `dashscope` |
| Amazon Nova | L | Native / account |
| Amazon OpenSearch - Vector Store | L | Retrieval / agents |
| Anthropic | T B V C L | Native adapter `anthropic` |
| Anyscale | L | Custom root (`hosted_*`) |
| Apertis AI (Stima API) | L | `apertis` |
| AssemblyAI | V | Speech |
| AWS Bedrock | T B V C L | Native / account |
| AWS Bedrock Mantle | T B | Native / account |
| AWS Claude Platform | T V | Separate work |
| AWS S3 Vectors | L | Retrieval / agents |
| AWS SageMaker | T B L | Native / account |
| Azure | B V | Native / account |
| Azure AI | L | Native / account |
| Azure AI Foundry | T | Native / account |
| Azure Model Router | B | Native / account |
| Azure OpenAI | T C L | Native / account |
| Baseten | T B V C L | `baseten` |
| Black Forest Labs | V L | Media |
| Boundless | V | `boundless` |
| Browserbase | V | Retrieval / agents |
| ByteDance | V | `volcengine` |
| BytePlus | B | `byteplus` |
| Bytez | L | `bytez` |
| Callstack | V | Unverified |
| Cartesia | T C | Speech |
| Cerebras | T B V C L | `cerebras` |
| ChatGPT Subscription | L | Native / account |
| Chutes | L | `chutes` |
| Clarifai | L | No public API |
| CLF AI Gateway | L | `clf` |
| Cloudera | T | Native / account |
| Cloudflare | B | Native / account |
| Cloudflare Workers AI | C L | Native / account |
| Codestral API [Mistral AI] | L | Unverified |
| Cognition | L | No public API |
| Cohere | T B V C L | `cohere` |
| CometAPI | L | `cometapi` |
| CompactifAI | L | `compactifai` |
| CoralBricks | L | `coralbricks` |
| CoreWeave | T L | `coreweave` |
| CoreWeave (wandb) | L | `coreweave` |
| Crusoe | T V L | `crusoe` |
| Custom API Server (Custom Format) | L | Custom root (`hosted_*`) |
| Custom Endpoints | T | Custom root (`hosted_*`) |
| Cysuo | L | `cysuo` |
| Dashscope API (Qwen models) | L | `dashscope` |
| Databricks | T B L | Native / account |
| DataRobot | L | Custom root (`hosted_*`) |
| Deepgram | T V C L | Speech |
| DeepInfra | T V L | `deepinfra` |
| DeepSeek | B V C L | `deepseek` |
| DigitalOcean | V | `digitalocean` |
| Docker Model Runner | L | Separate work |
| Eden AI | L | `edenai` |
| ElevenLabs | T B V C L | Speech |
| Elorian | V | `elorian` |
| EmpirioLabs AI | L | `empiriolabs` |
| Exa | V | Retrieval / agents |
| Fal AI | C L | Media |
| Featherless AI | L | `featherless` |
| Fireworks AI | T B V L | `fireworks` |
| Fish Audio | V | Speech |
| FriendliAI | V L | `friendli` |
| Galadriel | L | No public API |
| Gemini Enterprise Agent Platform | L | Native / account |
| Github | L | No public API |
| GitHub Copilot | B L | Native / account |
| GMI Cloud | L | `gmi` |
| Gnani | L | Speech |
| Google Gemini | T B V C L | `gemini` |
| Google Vertex AI | T B V C | Native / account |
| GradientAI | L | `digitalocean` |
| Gradium | L | Speech |
| Groq | T B V C L | `groq` |
| Helicone | L | `helicone` |
| Heroku | L | Custom root (`hosted_*`) |
| HeyGen | V | Media |
| Hostinger AI Router | L | `hostinger` |
| Hugging Face | B C L | `huggingface` |
| Humans& | V | Needs adapter |
| Hyperbolic | L | `hyperbolic` |
| Ideogram | C | Media |
| Inception | L | `inception` |
| Inference APIs | L | `inferenceapis` |
| Inference.net | V | `inference` |
| Infinity | L | Separate work |
| Interfaze | V | `interfaze` |
| Inworld | V | Speech |
| io.net | T | `ionet` |
| Jev | T | Not chat completions |
| Jina AI | L | Retrieval / agents |
| Juice AI | V | Not chat completions |
| Kimchi | B | `kimchi` |
| Kling AI | V | Media |
| Lambda AI | L | No public API |
| LangChain | V | Retrieval / agents |
| LangGraph | L | Retrieval / agents |
| Lemonade | L | Separate work |
| Liquid AI | V | `liquid` |
| LiteLLM Proxy (LLM Gateway) | L | Local runtime |
| Llamafile | L | Separate work |
| LlamaGate | L | Unverified |
| LM Studio | L | Local server `lmstudio` |
| Lyceum | L | `lyceum` |
| MachGen | B | Not chat completions |
| Manus | L | Not chat completions |
| Meituan LongCat | V | `longcat` |
| Meta | V | `meta` |
| Meta Llama | L | No public API |
| Meta Model API | L | `meta` |
| Microsoft 365 Copilot | L | Native / account |
| Microsoft Foundry | T | Native / account |
| Milvus - Vector Store | L | Retrieval / agents |
| MiniMax | B V L | `minimax` |
| Mistral AI | T B V C L | `mistral` |
| Mixedbread | V | Retrieval / agents |
| Modaic | V | Not chat completions |
| Modal | V | Custom root (`hosted_*`) |
| MongoDB - Vector Store (BETA) | L | Retrieval / agents |
| Moonshot AI | V L | `moonshot` |
| Morph | V L | `morph` |
| Nace AI | V | Not chat completions |
| Nace Drex | L | Not chat completions |
| Nace OCR | L | Retrieval / agents |
| Nadir | L | `nadir` |
| NanoGPT | L | `nanogpt` |
| Nebius | B V L | `nebius` |
| Neosantara | L | `neosantara` |
| NLP Cloud | L | Needs adapter |
| Novita AI | V L | `novita` |
| Nscale (EU Sovereign) | L | `nscale` |
| NVIDIA | V | `nvidia` |
| Nvidia NIM | L | `nvidia` |
| Nvidia Riva (Speech-to-Text) | L | Speech |
| Oathbreaker | L | `oathbreaker` |
| Ollama | B L | Separate work |
| OpenAI | T B V C L | `openai` |
| OpenAI-Compatible Endpoints | L | Custom root (`hosted_*`) |
| OpenCode | B | `opencode` |
| OpenCode Console | L | `opencode` |
| OpenCode Go | L | Needs adapter |
| OpenInfer | L | `openinfer` |
| OpenRouter | T B C L | `openrouter` |
| Oracle Cloud Infrastructure (OCI) | L | Native / account |
| OVHCloud AI Endpoints | L | `ovh` |
| Parallel AI | V C | Retrieval / agents |
| Parasail | B V | `parasail` |
| Pareto Inference | V | Needs adapter |
| Particle.AI | V | `particle` |
| Perplexity | T B V C L | Native / account |
| Petals | L | Separate work |
| PipeShift | T | `pipeshift` |
| Piris Labs | V | `pirislabs` |
| Poe | L | `poe` |
| Predibase | L | No public API |
| Prism | L | `prism` |
| Prodia | V | Media |
| PublicAI | L | `publicai` |
| Pydantic AI Agents | L | Retrieval / agents |
| QuiverAI | V | Media |
| QwenCloud and Qianwen AI Platform (Qwen models) | L | `qwencloud` |
| RAGFlow | L | Retrieval / agents |
| RAGFlow Vector Stores | L | Retrieval / agents |
| Recraft | V L | Media |
| Recursive | V | No public API |
| Reflection | V | `reflection` |
| Refuseless | L | `refuseless` |
| Reka | L | `reka` |
| Relace | V | `relace` |
| Replicate | B C L | Native / account |
| Resemble AI | T | Speech |
| ResetData | L | `resetdata` |
| Ringg.AI | T | Speech |
| Runware | B V | Media |
| Runway ML | B L | Media |
| Sail Research | V | `sail` |
| Sakana AI | V | `sakana` |
| SambaNova | T L | `sambanova` |
| SAP Generative AI Hub | L | Native / account |
| Sarvam AI | B L | `sarvam` |
| ScaleDown | V L | Not chat completions |
| Scaleway | L | `scaleway` |
| SCX.ai | T V L | `scx` |
| Self-Hosted | T | Separate work |
| SGLang | B | Local server `sglang` |
| SiliconFlow | T | `siliconflow` |
| Smallest AI | T | Speech |
| Snowflake Cortex | T L | Native / account |
| Soniox | B L | Speech |
| Stability AI | L | Media |
| Stealth | V | Unverified |
| StepFun | V | `stepfun` |
| Strands Decider | L | Retrieval / agents |
| StreamLake | V L | `streamlake` |
| Subconscious | V | `subconscious` |
| SubQ | T | `subq` |
| Subquadratic | V | `subq` |
| Synthetic | L | `synthetic` |
| Tako | V | Not chat completions |
| Telnyx | V | Speech |
| Tencent Cloud | V | `tencent` |
| Tencent TokenHub | L | `tencent` |
| Tensormesh | L | `tensormesh` |
| Thinking Machines | V | `thinking_machines` |
| Together AI | T V L | `together` |
| Topaz Labs | V L | Media |
| Triton Inference Server | L | Separate work |
| TypeSafe | T B V | Not chat completions |
| Upstage | V | `upstage` |
| v0 | L | No public API |
| Valkey - Vector Store | L | Retrieval / agents |
| Vercel AI Gateway | L | `vercel` |
| vLLM | B L | Local server `vllm` |
| Volcano Engine (Volcengine) | L | `volcengine` |
| Voyage AI by MongoDB | V L | Retrieval / agents |
| Wafer | T B V | `wafer` |
| Wally | L | `wally` |
| WatsonX | L | Native / account |
| xAI | T B V C L | `xai` |
| Xiaomi | V | `xiaomi` |
| Xiaomi MiMo | L | `xiaomi` |
| Xinference [Xorbits Inference] | L | Separate work |
| Z.AI | V L | `zai` |
| ZeroGPU | L | `zerogpu` |
| Zoom AI Services | L | Not chat completions |
