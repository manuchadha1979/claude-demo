import os
import subprocess
import sys

import anthropic

from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

MODELS = [
    "claude-sonnet-4-6",
    "claude-opus-4-7",
    "claude-haiku-4-5-20251001",
]

PROMPT = "hello world!"


TOKEN_HELPER = os.path.expanduser("~/.claude/aigw-token-helper-darwin-arm64")


#what does this code do? It defines a function get_gateway_client() that retrieves an Okta JWT token using a subprocess call to a helper script, and then creates and returns an instance of the anthropic.Anthropic client with that token. If the token retrieval fails, it prints an error message and exits the program.
def get_gateway_client():
    """Client for the AI gateway, which requires an Okta JWT (Bearer), not an API key."""
    try:
        #what subprocess.run() does is it runs the command specified in the list, captures its output, and returns a CompletedProcess object. The command being run is TOKEN_HELPER with the argument "--quiet". The output is captured and returned
        # what's TOKEN_HELPER? It's a path to a helper script that retrieves an Okta JWT token for the AI gateway. The script is located at ~/.claude/aigw-token-helper-darwin-arm64.
        #what's the logic of tokenhelper script in ~/.claude/aigw-token-helper-darwin-arm64? The logic of the token helper script is to retrieve an Okta JWT token for the AI gateway. It likely interacts with the Okta authentication system to obtain a valid token, which is then used for authenticating requests to the AI gateway. The "--quiet" argument suppresses any unnecessary output, returning only the token itself.
        # When an AI client (such as Claude Code, Claude Desktop, Codex CLI, or Hermes) initiates a session, it invokes the helper binary. The binary reads the requested provider's API token from secure storage (like macOS Keychain) and writes only that raw token to standard output (stdout) for the client to use.
        # what is secure storage (like macOS Keychain) and how did the key get there? Secure storage, such as macOS Keychain, is a system-provided service that securely stores sensitive information like passwords, API tokens, and cryptographic keys. The key (API token) gets there typically through a user action or an application that requests the user to save their credentials. For example, when a user logs into a service for the first time, they may be prompted to save their credentials in the Keychain for future use. The Keychain encrypts this data and restricts access to authorized applications and users only.
        token = subprocess.run(
            [TOKEN_HELPER, "--quiet"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except Exception as e:
        print(f"failed to get gateway token {e}")
        sys.exit(1)
    # anthropic.Anthropic(auth_token=token, api_key=None) creates an instance of the anthropic.Anthropic client, which is used to interact with the Anthropic API. The auth_token parameter is set to the retrieved Okta JWT token, and the api_key parameter is set to None since the gateway uses token-based authentication instead of API keys.
    # what are the other ways to create an instance of the anthropic.Anthropic client? You can create an instance of the anthropic.Anthropic client using either an API key or an auth token. Here are the two ways:
    # 1. Using an API key:
    # client = anthropic.Anthropic(api_key="your_api_key_here")
    # 2. Using an auth token (as shown in the code):    
    return anthropic.Anthropic(auth_token=token, api_key=None)


def get_anthropic_client():
    if os.environ.get("ANTHROPIC_BASE_URL"):
        return get_gateway_client()

    credential = DefaultAzureCredential()
    vault_client = SecretClient(
        vault_url="https://claude-demo-vault.vault.azure.net/", credential=credential
    )

    try:
        api_key = vault_client.get_secret("ANTHROPIC-API-KEY").value

        if not api_key or "..." in api_key:
            print("Error: Retrieved API key is empty or still a placeholder string!")
            sys.exit(1)
        return anthropic.Anthropic(api_key=api_key)

    except Exception as e:
        print(f"failed to fetch secret key {e}")
        sys.exit(1)


def run_models():
    client = get_anthropic_client()
    for model in MODELS:
        response = client.messages.create(
            model=model, max_tokens=256, messages=[{"role": "user", "content": PROMPT}]
        )

        print(f"\n-- {model} ---")
        print(f"Response: {response.content[0].text}")
        print(
            f"token IN/OUT: {response.usage.input_tokens}/{response.usage.output_tokens}"
        )
        print(f"stop reason {response.stop_reason}")


if __name__ == "__main__":
    run_models()
