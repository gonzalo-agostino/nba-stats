"""Version negotiation for endpoints that return nullable parlay metrics."""

from fastapi import HTTPException, Request

CLIENT_CONTRACT_HEADER = "X-NBA-Client-Contract"
PARLAY_CONTRACT = "2"


def require_parlay_contract(request: Request) -> None:
    # Query negotiation works with the old backend's cross-origin header allowlist.
    versions = request.headers.getlist(CLIENT_CONTRACT_HEADER)
    versions += request.query_params.getlist("client_contract")
    if versions and all(version == PARLAY_CONTRACT for version in versions):
        return

    raise HTTPException(
        status_code=409,
        detail=(
            "Actualizá NBA Stats y volvé a intentar. Recargá la página. "
            "Si el aviso sigue, cerrá todas las pestañas de NBA Stats y la app instalada, "
            "y volvé a abrirla con conexión."
        ),
        headers={"Cache-Control": "no-store"},
    )
