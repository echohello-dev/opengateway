from opengateway.providers import local_server


class LlamaCppProvider(local_server.LocalProvider):
    server = "llamacpp"
