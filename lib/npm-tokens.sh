# lib/npm-tokens.sh
# Pass the host's NPM_TOKEN_<NAME> variables (e.g. NPM_TOKEN_PERSONAL) into the container,
# alongside NPM_TOKEN, so a project's .npmrc can pick one:
#   //registry.npmjs.org/:_authToken=${NPM_TOKEN_PERSONAL}
# Sets NPM_TOKEN_ENV_ARGS to "-e NAME" pairs: docker reads each value from our
# environment, so tokens never appear on a command line.
collect_npm_token_env_args() {
    NPM_TOKEN_ENV_ARGS=()
    local name
    for name in $(compgen -e); do
        if [[ "$name" =~ ^NPM_TOKEN_[A-Za-z0-9_]+$ ]]; then
            NPM_TOKEN_ENV_ARGS+=(-e "$name")
        fi
    done
}
