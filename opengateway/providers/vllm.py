from opengateway.providers import local_server


class VLLMProvider(local_server.LocalProvider):
    server = "vllm"
