"""Hosted Chat Completions endpoints. See docs/providers.md for specifications."""

HOSTED_BASE_URLS = {
    "abliteration": "https://api.abliteration.ai/v1",
    "aiml": "https://api.aimlapi.com/v1",
    "apertis": "https://api.apertis.ai/v1",
    "baseten": "https://inference.baseten.co/v1",
    "boundless": "https://api.inference.boundless.network/v1",
    "byteplus": "https://ark.ap-southeast.bytepluses.com/api/v3",
    "bytez": "https://api.bytez.com/models/v2/openai/v1",
    "cerebras": "https://api.cerebras.ai/v1",
    "chutes": "https://llm.chutes.ai/v1",
    "clf": "https://api.clfaigateway.dev/v1",
    "cohere": "https://api.cohere.ai/compatibility/v1",
    "cometapi": "https://api.cometapi.com/v1",
    "compactifai": "https://api.compactif.ai/v1",
    "coralbricks": "https://inference.coralbricks.ai/v1",
    "coreweave": "https://api.inference.wandb.ai/v1",
    "crusoe": "https://api.inference.crusoecloud.com/v1",
    "cysuo": "https://api.cysuo.com/v1",
    "dashscope": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    "deepinfra": "https://api.deepinfra.com/v1/openai",
    "deepseek": "https://api.deepseek.com",
    "digitalocean": "https://inference.do-ai.run/v1",
    "edenai": "https://api.edenai.run/v3",
    "elorian": "https://api.elorian.ai/v1",
    "empiriolabs": "https://api.empiriolabs.ai/v1",
    "featherless": "https://api.featherless.ai/v1",
    "fireworks": "https://api.fireworks.ai/inference/v1",
    "friendli": "https://api.friendli.ai/serverless/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "groq": "https://api.groq.com/openai/v1",
    "helicone": "https://ai-gateway.helicone.ai",
    "huggingface": "https://router.huggingface.co/v1",
    "inception": "https://api.inceptionlabs.ai/v1",
    "inference": "https://api.inference.net/v1",
    "minimax": "https://api.minimax.io/v1",
    "mistral": "https://api.mistral.ai/v1",
    "moonshot": "https://api.moonshot.ai/v1",
    "morph": "https://api.morphllm.com/v1",
    "nanogpt": "https://nano-gpt.com/api/v1",
    "nebius": "https://api.tokenfactory.nebius.com/v1",
    "novita": "https://api.novita.ai/openai/v1",
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "ovh": "https://ai-routers.eu-west-gra.ai.cloud.ovh.net/v1",
    "poe": "https://api.poe.com/v1",
    "sambanova": "https://api.sambanova.ai/v1",
    "sarvam": "https://api.sarvam.ai/v1",
    "scaleway": "https://api.scaleway.ai/v1",
    "siliconflow": "https://api.siliconflow.com/v1",
    "stepfun": "https://api.stepfun.ai/v1",
    "synthetic": "https://api.synthetic.new/v1",
    "together": "https://api.together.ai/v1",
    "vercel": "https://ai-gateway.vercel.sh/v1",
    "volcengine": "https://ark.cn-beijing.volces.com/api/v3",
    "wafer": "https://pass.wafer.ai/v1",
    "xai": "https://api.x.ai/v1",
    "zai": "https://api.z.ai/api/paas/v4",
}


def hosted_name(provider_module: str) -> str | None:
    prefix = "opengateway.providers."
    if provider_module.startswith(prefix):
        name = provider_module[len(prefix) :]
        if name in HOSTED_BASE_URLS or name.startswith("hosted_"):
            return name
    return None
