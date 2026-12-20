import ast

from electrumsv.daemon import get_rpc_credentials
from electrumsv.simple_config import SimpleConfig


def test_empty_rpc_password_is_regenerated_and_saved(tmp_path):
    config = SimpleConfig(
        options={"electrum_sv_path": str(tmp_path)},
        read_user_config_function=lambda _: {
            "rpcuser": "user",
            "rpcpassword": "",
        },
        read_user_dir_function=lambda: str(tmp_path),
    )

    username, password = get_rpc_credentials(config)

    assert username == "user"
    assert password
    assert config.get("rpcpassword") == password

    with open(tmp_path / "config", "r") as config_file:
        saved_config = ast.literal_eval(config_file.read())

    assert saved_config["rpcpassword"] == password
