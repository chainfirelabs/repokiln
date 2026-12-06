import argparse

parser = argparse.ArgumentParser()
parser.add_argument(
    "command",
    choices=(
        "api",
        "controller",
        "measure",
        "authorize",
        "reset-local-admin",
        "bootstrap-credentials",
        "replication-gateway",
    ),
)
arguments, extra = parser.parse_known_args()
if arguments.command == "api":
    import uvicorn

    uvicorn.run(
        "repokiln_app.api:create_app",
        factory=True,
        host="0.0.0.0",
        port=8080,
        proxy_headers=False,
        access_log=False,
    )
elif arguments.command == "replication-gateway":
    import uvicorn
    uvicorn.run("repokiln_app.replication_gateway:create_app", factory=True, host="0.0.0.0", port=8085, access_log=False)
elif arguments.command == "authorize":
    import uvicorn

    uvicorn.run(
        "repokiln_app.credentials:create_authorizer",
        factory=True,
        host="0.0.0.0",
        port=8082,
        access_log=False,
        proxy_headers=False,
    )
elif arguments.command == "reset-local-admin":
    from .local_auth import recovery

    recovery()
elif arguments.command == "bootstrap-credentials":
    from .credential_bootstrap import main

    main()
elif arguments.command == "controller":
    from .controller import main

    main()
else:
    import sys
    from .measure import main

    sys.argv = [sys.argv[0]] + extra
    main()
