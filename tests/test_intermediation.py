import json
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
import respx

from conftest import make_client
from twila_credicarro import (
    ActionOwner,
    ActiveStep,
    BiometryStatus,
    CredicarroBusinessRuleError,
    DepositAccountType,
    DocumentStatus,
    PendingActionKind,
    ProposalDetails,
    ProposalEventReason,
    ProposalParticipant,
    ProposalParticipantState,
    ProposalSellerState,
    ProposalStatus,
    ProposalStep,
    ProposalType,
    Seller,
    SellerCompany,
    SellerDecision,
    SellerDepositAccount,
    SellerNotificationRequest,
    SellerPersonType,
    StepSituation,
    parse_webhook_payload,
)
from twila_credicarro._internal.idempotency.idempotency_classifier import is_retry_safe, requires_idempotency_key

PROPOSAL_ID = "bea8d060-f93d-48eb-b6c4-45f64483cdd9"

SELLER_WIRE: dict[str, Any] = {
    "cpf": "98765432100",
    "enum_biometria": 1,
    "biometria": "SESSAO_CRIADA",
    "status_ativo": {
        "enum_etapa": 5,
        "etapa": "CONTA_RECEBIMENTO",
        "enum_situacao": 1,
        "situacao": "AGUARDANDO_ENVIO",
        "enum_responsavel_acao": 2,
        "responsavel_acao": "INTEGRADOR",
    },
    "etapas_concluidas": [{"enum_etapa": 13, "etapa": "ACEITE_VENDEDOR", "data": "2026-10-12T15:10:00-03:00"}],
    "documentos": [{"enum_tipo": 5, "tipo": "COMPROVANTE_RESIDENCIA", "enum_status": 5, "status": "PENDENTE"}],
    "tipo_pessoa": "FISICA",
    "decisao": "ACEITO",
    "data_decisao": "2026-10-12T15:10:00-03:00",
    "link_biometria": "https://onboarding.exemplo.com/sessao/def456",
}

COMPANY_SELLER_WIRE: dict[str, Any] = {
    "status_ativo": {
        "enum_etapa": 14,
        "etapa": "DADOS_EMPRESA",
        "enum_situacao": 1,
        "situacao": "AGUARDANDO_ENVIO",
        "enum_responsavel_acao": 2,
        "responsavel_acao": "INTEGRADOR",
    },
    "tipo_pessoa": "JURIDICA",
    "cnpj": "11222333000181",
    "decisao": "ACEITO",
    "empresa": {
        "razao_social": "Loja Exemplo LTDA",
        "nome_fantasia": "Loja Exemplo",
        "cnpj": "11222333000181",
        "data_abertura": "2020-01-01",
    },
}


def _details(seller: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "id_proposta": PROPOSAL_ID,
        "enum_status": 2,
        "status": "APROVADA",
        "tipo": "Financing",
        "vendedor": seller,
        "intermediacao": True,
        **extra,
    }


def test_get_maps_the_individual_seller(mock_router: respx.MockRouter, token_route: respx.Route) -> None:
    mock_router.get(f"v2/proposal/{PROPOSAL_ID}").mock(return_value=httpx.Response(200, json=_details(SELLER_WIRE)))
    client = make_client()

    details = client.proposals.get(PROPOSAL_ID)
    client.close()

    assert details.is_intermediation is True
    seller = details.seller
    assert isinstance(seller, ProposalSellerState)
    assert seller.document == "98765432100"
    assert seller.cnpj is None
    assert seller.person_type is SellerPersonType.INDIVIDUAL
    assert seller.person_type_name == "FISICA"
    assert seller.decision is SellerDecision.ACCEPTED
    assert seller.decision_date == datetime(2026, 10, 12, 18, 10, tzinfo=timezone.utc)
    assert seller.biometry is BiometryStatus.SESSION_CREATED
    assert seller.biometry_link == "https://onboarding.exemplo.com/sessao/def456"
    assert seller.company is None
    assert seller.completed_steps[0].step is ProposalStep.SELLER_ACCEPTANCE
    assert seller.documents[0].status is DocumentStatus.PENDING
    assert [(a.participant, a.kind) for a in details.get_pending_actions()] == [
        (ProposalParticipant.SELLER, PendingActionKind.SEND_SELLER_DEPOSIT_ACCOUNT)
    ]


def test_get_maps_the_company_seller(mock_router: respx.MockRouter, token_route: respx.Route) -> None:
    mock_router.get(f"v2/proposal/{PROPOSAL_ID}").mock(
        return_value=httpx.Response(200, json=_details(COMPANY_SELLER_WIRE))
    )
    client = make_client()

    details = client.proposals.get(PROPOSAL_ID)
    client.close()

    seller = details.seller
    assert seller is not None
    assert seller.document == "11222333000181"
    assert seller.person_type is SellerPersonType.COMPANY
    assert seller.biometry is None
    assert seller.active_step is not None
    assert seller.active_step.step is ProposalStep.COMPANY_DETAILS
    assert seller.company is not None
    assert (seller.company.legal_name, seller.company.trade_name, seller.company.cnpj) == (
        "Loja Exemplo LTDA",
        "Loja Exemplo",
        "11222333000181",
    )
    assert seller.company.opening_date == "2020-01-01"
    assert [a.kind for a in details.get_pending_actions()] == [PendingActionKind.SEND_SELLER_COMPANY]


def test_unknown_person_type_and_decision_are_preserved_as_names() -> None:
    event = parse_webhook_payload(
        json.dumps(
            {
                "id_proposta": PROPOSAL_ID,
                "enum_status": 2,
                "status": "APROVADA",
                "motivo_evento": "VENDEDOR_ACEITOU",
                "vendedor": {"tipo_pessoa": "OUTRO", "decisao": "PENDENTE_NOVO"},
            }
        )
    )

    assert event.event_reason is ProposalEventReason.SELLER_ACCEPTED
    assert event.seller is not None
    assert (event.seller.person_type, event.seller.person_type_name) == (None, "OUTRO")
    assert (event.seller.decision, event.seller.decision_name) == (None, "PENDENTE_NOVO")


def test_webhook_maps_the_seller_and_refusal_reason() -> None:
    event = parse_webhook_payload(
        json.dumps(
            {
                "id_proposta": PROPOSAL_ID,
                "enum_status": 2,
                "status": "APROVADA",
                "motivo_evento": "VENDEDOR_RECUSOU",
                "vendedor": COMPANY_SELLER_WIRE,
            }
        )
    )

    assert event.event_reason is ProposalEventReason.SELLER_REFUSED
    assert event.seller is not None
    assert event.seller.company is not None
    assert [a.kind for a in event.get_pending_actions()] == [PendingActionKind.SEND_SELLER_COMPANY]


def test_proposal_without_seller_is_not_intermediation(mock_router: respx.MockRouter, token_route: respx.Route) -> None:
    body = _details(SELLER_WIRE, intermediacao=False)
    del body["vendedor"]
    mock_router.get(f"v2/proposal/{PROPOSAL_ID}").mock(return_value=httpx.Response(200, json=body))
    client = make_client()

    details = client.proposals.get(PROPOSAL_ID)
    client.close()

    assert details.seller is None
    assert details.is_intermediation is False


def _active(step: ProposalStep, owner: ActionOwner = ActionOwner.INTEGRATOR) -> ProposalParticipantState:
    return ProposalParticipantState(
        active_step=ActiveStep(step=step, situation=StepSituation.AWAITING_SUBMISSION, action_owner=owner)
    )


def _seller(step: ProposalStep, owner: ActionOwner = ActionOwner.INTEGRATOR) -> ProposalSellerState:
    return ProposalSellerState(
        active_step=ActiveStep(step=step, situation=StepSituation.AWAITING_SUBMISSION, action_owner=owner)
    )


def _proposal(**participants: Any) -> ProposalDetails:
    return ProposalDetails(
        id="p", number=1, simulation_id="s", status=ProposalStatus.APPROVED, type=ProposalType.FINANCING, **participants
    )


@pytest.mark.parametrize(
    "participants,expected",
    [
        (
            {"store": _active(ProposalStep.SELLER_NOTIFICATION)},
            [(ProposalParticipant.STORE, ProposalStep.SELLER_NOTIFICATION, PendingActionKind.NOTIFY_SELLER)],
        ),
        (
            {"seller": _seller(ProposalStep.SELLER_ACCEPTANCE, ActionOwner.CUSTOMER)},
            [(ProposalParticipant.SELLER, ProposalStep.SELLER_ACCEPTANCE, PendingActionKind.SEND_SELLER_DECISION)],
        ),
        (
            {"seller": _seller(ProposalStep.DEPOSIT_ACCOUNT)},
            [(ProposalParticipant.SELLER, ProposalStep.DEPOSIT_ACCOUNT, PendingActionKind.SEND_SELLER_DEPOSIT_ACCOUNT)],
        ),
        (
            {"seller": _seller(ProposalStep.COMPANY_DETAILS)},
            [(ProposalParticipant.SELLER, ProposalStep.COMPANY_DETAILS, PendingActionKind.SEND_SELLER_COMPANY)],
        ),
        (
            {"seller": _seller(ProposalStep.VEHICLE_DETAILS)},
            [(ProposalParticipant.SELLER, ProposalStep.VEHICLE_DETAILS, PendingActionKind.SEND_VEHICLE_DETAILS)],
        ),
        (
            {"seller": _seller(ProposalStep.DOCUMENT_SUBMISSION)},
            [(ProposalParticipant.SELLER, ProposalStep.DOCUMENT_SUBMISSION, PendingActionKind.SEND_DOCUMENTS)],
        ),
        (
            {"buyer": _active(ProposalStep.DEPOSIT_ACCOUNT)},
            [(ProposalParticipant.BUYER, ProposalStep.DEPOSIT_ACCOUNT, PendingActionKind.SEND_DEPOSIT_ACCOUNT)],
        ),
        ({"buyer": _active(ProposalStep.SELLER_NOTIFICATION)}, []),
        ({"store": _active(ProposalStep.SELLER_NOTIFICATION, ActionOwner.CREDICARRO)}, []),
        ({"seller": _seller(ProposalStep.SELLER_ACCEPTANCE, ActionOwner.CREDICARRO)}, []),
        ({"seller": _seller(ProposalStep.SELLER_ACCEPTANCE, ActionOwner.INTEGRATOR)}, []),
        ({"seller": _seller(ProposalStep.SELLER_ACCEPTANCE, ActionOwner.NONE)}, []),
        ({"store": _active(ProposalStep.SELLER_ACCEPTANCE, ActionOwner.CUSTOMER)}, []),
        ({"seller": _seller(ProposalStep.COMPANY_DETAILS, ActionOwner.CUSTOMER)}, []),
    ],
)
def test_pending_actions_for_the_intermediation_steps(participants: dict[str, Any], expected: list[Any]) -> None:
    actions = _proposal(**participants).get_pending_actions()

    assert [(a.participant, a.step, a.kind) for a in actions] == expected
    assert all(a.document_types == () for a in actions if a.kind is not PendingActionKind.SEND_DOCUMENTS)


def test_request_seller_notification(mock_router: respx.MockRouter, token_route: respx.Route) -> None:
    route = mock_router.post(f"v2/proposal/{PROPOSAL_ID}/seller/notification").mock(
        return_value=httpx.Response(202, text="Accepted")
    )
    client = make_client()

    result = client.proposals.request_seller_notification(
        PROPOSAL_ID,
        SellerNotificationRequest(SellerPersonType.INDIVIDUAL, "vendedor@exemplo.com", "+55 (11) 99999-9999"),
    )
    client.close()

    assert result is None
    assert json.loads(route.calls.last.request.content) == {
        "tipo_pessoa": "FISICA",
        "email": "vendedor@exemplo.com",
        "celular": "+55 (11) 99999-9999",
    }
    assert "idempotency-key" not in route.calls.last.request.headers


@pytest.mark.parametrize(
    "seller,expected",
    [
        (
            Seller(SellerPersonType.INDIVIDUAL, "Maria", "v@exemplo.com", "+55 (11) 99999-9999", cpf="98765432100"),
            {
                "tipo_pessoa": "FISICA",
                "nome": "Maria",
                "email": "v@exemplo.com",
                "celular": "+55 (11) 99999-9999",
                "cpf": "98765432100",
            },
        ),
        (
            Seller(SellerPersonType.COMPANY, "Loja LTDA", "l@exemplo.com", "+55 (11) 3333-4444", cnpj="11222333000181"),
            {
                "tipo_pessoa": "JURIDICA",
                "nome": "Loja LTDA",
                "email": "l@exemplo.com",
                "celular": "+55 (11) 3333-4444",
                "cnpj": "11222333000181",
            },
        ),
    ],
)
def test_send_seller(
    mock_router: respx.MockRouter, token_route: respx.Route, seller: Seller, expected: dict[str, Any]
) -> None:
    route = mock_router.post(f"v2/proposal/{PROPOSAL_ID}/seller").mock(return_value=httpx.Response(201, text="Created"))
    client = make_client()

    client.proposals.send_seller(PROPOSAL_ID, seller)
    client.close()

    assert json.loads(route.calls.last.request.content) == expected


@pytest.mark.parametrize(
    "seller",
    [
        Seller(SellerPersonType.INDIVIDUAL, "Maria", "v@exemplo.com", "+55 (11) 99999-9999"),
        Seller(SellerPersonType.INDIVIDUAL, "Maria", "v@exemplo.com", "+55 (11) 99999-9999", "98765432100", "1"),
        Seller(SellerPersonType.COMPANY, "Loja", "l@exemplo.com", "+55 (11) 99999-9999", cpf="98765432100"),
        Seller(SellerPersonType.COMPANY, "Loja", "l@exemplo.com", "+55 (11) 99999-9999"),
    ],
)
def test_send_seller_validates_the_document_by_person_type(seller: Seller) -> None:
    client = make_client()

    with pytest.raises(ValueError):
        client.proposals.send_seller(PROPOSAL_ID, seller)
    client.close()


@pytest.mark.parametrize("decision,wire", [(SellerDecision.ACCEPTED, "ACEITO"), (SellerDecision.REFUSED, "RECUSADO")])
def test_send_seller_decision(
    mock_router: respx.MockRouter, token_route: respx.Route, decision: SellerDecision, wire: str
) -> None:
    route = mock_router.post(f"v2/proposal/{PROPOSAL_ID}/seller/decision").mock(return_value=httpx.Response(204))
    client = make_client()

    client.proposals.send_seller_decision(PROPOSAL_ID, decision)
    client.close()

    assert json.loads(route.calls.last.request.content) == {"decisao": wire}


def test_send_seller_decision_rejects_informed() -> None:
    client = make_client()

    with pytest.raises(ValueError):
        client.proposals.send_seller_decision(PROPOSAL_ID, SellerDecision.INFORMED)
    client.close()


def test_send_seller_deposit_account(mock_router: respx.MockRouter, token_route: respx.Route) -> None:
    route = mock_router.post(f"v2/proposal/{PROPOSAL_ID}/seller/deposit-account").mock(return_value=httpx.Response(204))
    client = make_client()

    client.proposals.send_seller_deposit_account(
        PROPOSAL_ID,
        SellerDepositAccount("11.222.333/0001-81", "001", "1234", "5", "123456", "7", DepositAccountType.CHECKING),
    )
    client.close()

    assert json.loads(route.calls.last.request.content) == {
        "documentoTitular": "11.222.333/0001-81",
        "codigoBanco": "001",
        "agencia": "1234",
        "digitoAgencia": "5",
        "conta": "123456",
        "digitoConta": "7",
        "tipoConta": "CORRENTE",
    }


def test_send_seller_company(mock_router: respx.MockRouter, token_route: respx.Route) -> None:
    route = mock_router.post(f"v2/proposal/{PROPOSAL_ID}/seller/company").mock(return_value=httpx.Response(204))
    client = make_client()

    client.proposals.send_seller_company(
        PROPOSAL_ID,
        SellerCompany(
            legal_name="Loja Exemplo LTDA",
            trade_name="Loja Exemplo",
            cnpj="11222333000181",
            email="contato@exemplo.com",
            phone="+55 (11) 99999-9999",
            opening_date=datetime(2020, 1, 1, 10, 30),
        ),
    )
    client.close()

    assert json.loads(route.calls.last.request.content) == {
        "razao_social": "Loja Exemplo LTDA",
        "nome_fantasia": "Loja Exemplo",
        "cnpj": "11222333000181",
        "email": "contato@exemplo.com",
        "telefone": "+55 (11) 99999-9999",
        "data_abertura": "2020-01-01",
    }


def test_send_seller_company_requires_a_date() -> None:
    client = make_client()
    company = SellerCompany("Loja", "Loja", "11222333000181", "c@exemplo.com", "+55 (11) 99999-9999", "2020-01-01")  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        client.proposals.send_seller_company(PROPOSAL_ID, company)
    client.close()


@pytest.mark.parametrize(
    "path,retry_safe",
    [
        ("seller/notification", False),
        ("seller", False),
        ("seller/decision", False),
        ("seller/deposit-account", True),
        ("seller/company", False),
    ],
)
def test_seller_routes_send_no_idempotency_key(path: str, retry_safe: bool) -> None:
    full_path = f"v2/proposal/{PROPOSAL_ID}/{path}"

    assert requires_idempotency_key("POST", full_path) is False
    assert is_retry_safe("POST", full_path, False) is retry_safe


def test_seller_deposit_account_is_retried_and_seller_is_not(
    mock_router: respx.MockRouter, token_route: respx.Route
) -> None:
    deposit_responses = iter([httpx.Response(503), httpx.Response(204)])
    deposit = mock_router.post(f"v2/proposal/{PROPOSAL_ID}/seller/deposit-account").mock(
        side_effect=lambda request: next(deposit_responses)
    )
    seller = mock_router.post(f"v2/proposal/{PROPOSAL_ID}/seller").mock(return_value=httpx.Response(503))
    client = make_client()

    client.proposals.send_seller_deposit_account(
        PROPOSAL_ID, SellerDepositAccount("98765432100", "001", "1234", "5", "123456", "7", DepositAccountType.SAVINGS)
    )
    with pytest.raises(Exception):  # noqa: B017
        client.proposals.send_seller(
            PROPOSAL_ID, Seller(SellerPersonType.INDIVIDUAL, "M", "v@e.com", "+55 (11) 99999-9999", cpf="98765432100")
        )
    client.close()

    assert deposit.call_count == 2
    assert seller.call_count == 1


def test_business_rule_error_from_a_seller_route(mock_router: respx.MockRouter, token_route: respx.Route) -> None:
    mock_router.post(f"v2/proposal/{PROPOSAL_ID}/seller/decision").mock(
        return_value=httpx.Response(
            422,
            json={"tipo": "Seller.Integration.DecisionOnlySelfManaged", "titulo": "Regra", "status": 422},
        )
    )
    client = make_client()

    with pytest.raises(CredicarroBusinessRuleError) as raised:
        client.proposals.send_seller_decision(PROPOSAL_ID, SellerDecision.ACCEPTED)
    client.close()

    assert raised.value.error_code == "Seller.Integration.DecisionOnlySelfManaged"


def test_seller_types_mask_personal_data_in_repr() -> None:
    seller = Seller(SellerPersonType.INDIVIDUAL, "Maria", "v@exemplo.com", "+55 (11) 99999-9999", cpf="98765432100")
    account = SellerDepositAccount("98765432100", "001", "1234", "5", "123456", "7", DepositAccountType.CHECKING)
    state = ProposalSellerState(document="98765432100", biometry_link="https://x")

    assert "98765432100" not in repr(seller) and "v@exemplo.com" not in repr(seller)
    assert "98765432100" not in repr(account) and "123456" not in repr(account)
    assert "98765432100" not in repr(state) and "https://x" not in repr(state)


def test_wire_values_of_the_seller_enums() -> None:
    assert [item.value for item in SellerPersonType] == ["FISICA", "JURIDICA"]
    assert [item.value for item in SellerDecision] == ["INFORMADO", "ACEITO", "RECUSADO"]
