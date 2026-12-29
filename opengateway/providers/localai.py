from opengateway.providers import local_server


class LocalAIProvider(local_server.LocalProvider):
    server = "localai"
