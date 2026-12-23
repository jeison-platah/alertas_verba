"""
Alertas de Conta — Platah
Roda todo dia (seg-sex) via Railway cron
Verifica status de pagamento e orçamento nas contas de anúncio
Cada problema gera uma mensagem separada (para encaminhar ao cliente)
Destinatários: Jeison + Maicon
"""

import os
import requests
from datetime import date, timedelta

# ─── Config ───────────────────────────────────────────────────────────────────

WINDSOR_API_KEY   = os.environ["WINDSOR_API_KEY"]
ZAPI_INSTANCE     = os.environ["ZAPI_INSTANCE"]
ZAPI_TOKEN        = os.environ["ZAPI_TOKEN"]
ZAPI_CLIENT_TOKEN = os.environ["ZAPI_CLIENT_TOKEN"]

ALERT_RECIPIENTS = [
    os.environ.get("WHATSAPP_GROUP", "554792362534-1618425738"),  # [ ∆ Platah ] - TEAM
]

# ─── Contas por cliente ───────────────────────────────────────────────────────

META_ACCOUNTS = {
    "Oimu":         ["3132055553730364", "356767994192116"],
    "Kukiê":        ["736573021440943"],
    "Infanti":      ["943835795646882", "2395094684162485"],
    "Vic & Johnny": ["342095542654544"],
    "Undertop":     ["446436329249349", "8262146623914189"],
    "787 Shirts":   ["345077603197566"],
    "Monnari":      ["267750700965455"],
    "Serinah":      ["1697338310459624"],
    "Di`Vitória":   ["1673877057045604"],
    "Talinda":      ["4567188349978964"],
}

GOOGLE_ACCOUNTS = {
    "Oimu":         ["7132104797"],
    "Kukiê":        ["4026094180"],
    "Infanti":      ["1383946764"],
    "Vic & Johnny": ["2798923099"],
    "Undertop":     ["2341810352"],
    "787 Shirts":   ["2276201464"],
    "Monnari":      ["4241884415"],
    "Serinah":      ["9882984023"],
    "Di`Vitória":   ["3895975688"],
}

TIKTOK_ACCOUNTS = {
    "787 Shirts": ["7060470095306375170"],
}

# Status Meta Ads → descrição legível
META_STATUS = {
    1: None,           # Ativa — sem alerta
    2: "conta desativada",
    3: "problema de pagamento (unsettled)",
    7: "conta em revisão de risco",
    9: "verba esgotada ou cartão recusado",
}

# Fontes que não responderam nesta rodada: sem elas o "tudo OK" seria falso
FALHAS = []

# Google Ads pré-pago/com limite: avisa quando o saldo restante fica abaixo deste valor
SALDO_MINIMO = 500.0
# Marcas da Texpa: mínimo maior
SALDO_MINIMO_CLIENTE = {"Oimu": 1000.0, "Kukiê": 1000.0, "Infanti": 1000.0, "Vic & Johnny": 1000.0}
# Meta pré-pago com recarga automática: o "limite" é a soma dos depósitos e o que resta é o saldo,
# que fica sempre baixo. Só avisa abaixo deste valor (sinal de que a recarga falhou).
META_PREPAGO_MINIMO = {"Serinah": 100.0}
# Quem recarrega aos poucos: avisa quando o saldo cobre menos que estes dias no ritmo atual
DIAS_MINIMOS_CLIENTE = {}   # cliente: dias de gasto médio que o saldo precisa cobrir
# Não avisa saldo baixo, só o "sem gasto ontem" (787 recarrega todo dia; Di`Vitória recarrega no cartão)
SEM_AVISO_SALDO = {"787 Shirts", "Di`Vitória"}


def brl(v):
    return "R$ {:,.2f}".format(v).replace(",", "X").replace(".", ",").replace("X", ".")

# ─── WhatsApp ─────────────────────────────────────────────────────────────────

def send_whatsapp(text):
    url = f"https://api.z-api.io/instances/{ZAPI_INSTANCE}/token/{ZAPI_TOKEN}/send-text"
    headers = {"Content-Type": "application/json", "Client-Token": ZAPI_CLIENT_TOKEN}
    for recipient in ALERT_RECIPIENTS:
        resp = requests.post(url, headers=headers,
                             json={"phone": recipient, "message": text}, timeout=15)
        print(f"  {'OK' if resp.ok else 'ERRO'} -> {recipient}")

# ─── Meta Ads — status das contas ─────────────────────────────────────────────

def verificar_meta():
    """Consulta status de cada conta Meta via Graph API. Retorna lista de alertas."""
    token_resp = requests.get(
        "https://connectors.windsor.ai/facebook",
        params={
            "api_key":  WINDSOR_API_KEY,
            "fields":   "account_id,account_status",
            "accounts": ",".join(a for contas in META_ACCOUNTS.values() for a in contas),
            "date_from": date.today().strftime("%Y-%m-%d"),
            "date_to":   date.today().strftime("%Y-%m-%d"),
        },
        timeout=60,
    )
    rows = token_resp.json() if token_resp.ok else []
    if isinstance(rows, dict):
        rows = rows.get("data", [])
    if not token_resp.ok or not rows:
        FALHAS.append(f"Meta Ads (Windsor respondeu {token_resp.status_code})")
        return []

    # Mapeia account_id -> status
    status_map = {str(r.get("account_id", "")): r.get("account_status") for r in rows}

    alertas = []
    for cliente, contas in META_ACCOUNTS.items():
        for account_id in contas:
            status = status_map.get(str(account_id))
            if status is None:
                continue
            try:
                status = int(status)
            except (ValueError, TypeError):
                continue
            descricao = META_STATUS.get(status)
            if descricao:
                alertas.append((cliente, "Meta Ads", descricao, account_id))

    alertas += verificar_meta_gasto()
    return alertas


def windsor_meta(fields, de, ate):
    """Linhas do Windsor só das contas cadastradas (o Windsor devolve todas as contas do token)."""
    nossas = {a for contas in META_ACCOUNTS.values() for a in contas}
    resp = requests.get(
        "https://connectors.windsor.ai/facebook",
        params={"api_key": WINDSOR_API_KEY, "fields": fields, "accounts": ",".join(nossas),
                "date_from": str(de), "date_to": str(ate)},
        timeout=180,
    )
    rows = resp.json() if resp.ok else None
    if isinstance(rows, dict):
        rows = rows.get("data")
    if not resp.ok or rows is None:
        raise RuntimeError(f"Windsor respondeu {resp.status_code}")
    return [r for r in rows if str(r.get("account_id", "")) in nossas]


def verificar_meta_gasto():
    """Sem gasto ontem (conta que gastou nos últimos 30 dias) e limite de gasto da conta acabando."""
    alertas = []
    ontem = date.today() - timedelta(days=1)

    # 1. Sem gasto ontem
    try:
        gasto = {}
        for r in windsor_meta("account_id,date,spend", ontem - timedelta(days=29), ontem):
            dias = gasto.setdefault(str(r["account_id"]), {})
            d = str(r.get("date", ""))[:10]
            dias[d] = dias.get(d, 0.0) + float(r.get("spend") or 0)
        for cliente, contas in META_ACCOUNTS.items():
            for account_id in contas:
                dias = gasto.get(account_id, {})
                if sum(dias.values()) > 0 and dias.get(str(ontem), 0) == 0:
                    alertas.append((cliente, "Meta Ads", "sem gasto ontem — possível verba esgotada", account_id))
    except Exception as e:
        print(f"  Meta gasto erro: {e}")
        FALHAS.append("Meta Ads (gasto de ontem)")

    # 2. Limite de gasto da conta (spend_cap): o Meta para de veicular quando o gasto chega nele.
    # Valores em centavos; spend_cap 0 = sem limite. amount_spent conta desde o último reset do limite.
    try:
        hoje = date.today()
        for r in windsor_meta("account_id,spend_cap,amount_spent", hoje, hoje):
            cap = float(r.get("spend_cap") or 0) / 100
            if cap <= 0:
                continue
            account_id = str(r["account_id"])
            cliente = next(c for c, contas in META_ACCOUNTS.items() if account_id in contas)
            resta = cap - float(r.get("amount_spent") or 0) / 100
            print(f"  Meta limite {cliente}: limite {cap:.2f} | resta {resta:.2f}")
            if cliente in META_PREPAGO_MINIMO:
                if resta < META_PREPAGO_MINIMO[cliente]:
                    alertas.append((
                        cliente, "Meta Ads",
                        f"saldo pré-pago acabando — restam {brl(max(resta, 0))} (a recarga automática pode ter falhado)",
                        account_id,
                    ))
            elif resta < SALDO_MINIMO_CLIENTE.get(cliente, SALDO_MINIMO):
                alertas.append((
                    cliente, "Meta Ads",
                    f"limite de gasto da conta acabando — restam {brl(max(resta, 0))} de {brl(cap)}",
                    account_id,
                ))
    except Exception as e:
        print(f"  Meta limite erro: {e}")
        FALHAS.append("Meta Ads (limite de gasto)")

    return alertas


# ─── Google Ads — orçamento e cobrança ────────────────────────────────────────

def verificar_google():
    """Verifica orçamento e status de cobrança nas contas Google Ads."""
    dev_token     = os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN", "")
    client_id     = os.environ.get("GOOGLE_CLIENT_ID", "")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "")
    refresh_token = os.environ.get("GOOGLE_REFRESH_TOKEN", "")

    if not dev_token:
        return []

    try:
        token = requests.post("https://oauth2.googleapis.com/token", data={
            "client_id": client_id, "client_secret": client_secret,
            "refresh_token": refresh_token, "grant_type": "refresh_token",
        }, timeout=10).json()["access_token"]
    except Exception as e:
        print(f"  Google token erro: {e}")
        FALHAS.append("Google Ads (acesso recusado)")
        return []

    alertas = []

    for cliente, cids in GOOGLE_ACCOUNTS.items():
        for cid in cids:
            headers = {
                "Authorization":   f"Bearer {token}",
                "developer-token": dev_token,
                "login-customer-id": cid,
                "Content-Type":    "application/json",
            }

            # 1. Verifica status de cobrança
            try:
                resp = requests.post(
                    f"https://googleads.googleapis.com/v23/customers/{cid}/googleAds:search",
                    headers=headers,
                    json={"query": "SELECT billing_setup.status FROM billing_setup"},
                    timeout=30,
                )
                if resp.ok:
                    for row in resp.json().get("results", []):
                        status = row.get("billingSetup", {}).get("status", "")
                        # PENDING = fatura em processamento (normal), ignora
                        # Só alerta em status realmente problemáticos
                        if status in ("CANCELLED", "PENDING_USER_INPUT"):
                            alertas.append((
                                cliente, "Google Ads",
                                f"problema de cobrança ({status.lower().replace('_', ' ')})",
                                cid
                            ))
            except Exception as e:
                print(f"  Google billing erro {cid}: {e}")

            # 2. Gasto zero ontem = possível verba esgotada
            try:
                yesterday = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
                # Busca gasto de TODAS as campanhas (qualquer status) ontem
                resp = requests.post(
                    f"https://googleads.googleapis.com/v23/customers/{cid}/googleAds:search",
                    headers=headers,
                    json={"query": (
                        f"SELECT metrics.cost_micros FROM campaign "
                        f"WHERE segments.date = '{yesterday}'"
                    )},
                    timeout=30,
                )
                if resp.ok:
                    results = resp.json().get("results", [])
                    total = sum(
                        float(r.get("metrics", {}).get("costMicros", 0))
                        for r in results
                    )
                    # Verifica se há ao menos uma campanha ativa
                    resp_ativas = requests.post(
                        f"https://googleads.googleapis.com/v23/customers/{cid}/googleAds:search",
                        headers=headers,
                        json={"query": (
                            "SELECT campaign.id FROM campaign "
                            "WHERE campaign.status = 'ENABLED'"
                        )},
                        timeout=30,
                    )
                    tem_ativas = bool(resp_ativas.ok and resp_ativas.json().get("results", []))
                    if tem_ativas and total == 0:
                        alertas.append((
                            cliente, "Google Ads",
                            "sem gasto ontem — possível verba esgotada",
                            cid
                        ))
            except Exception as e:
                print(f"  Google gasto erro {cid}: {e}")

            # 3. Saldo baixo (pagamento manual/pré-pago): limite do orçamento da conta menos o
            # que já foi veiculado, comparado ao gasto médio dos últimos 7 dias
            try:
                resp = requests.post(
                    f"https://googleads.googleapis.com/v23/customers/{cid}/googleAds:search",
                    headers=headers,
                    json={"query": (
                        "SELECT account_budget.status, account_budget.approved_end_date_time, "
                        "account_budget.approved_spending_limit_type, "
                        "account_budget.approved_spending_limit_micros, "
                        "account_budget.adjusted_spending_limit_micros, "
                        "account_budget.amount_served_micros FROM account_budget"
                    )},
                    timeout=30,
                )
                agora = date.today().strftime("%Y-%m-%d")
                saldo = None
                for row in (resp.json().get("results", []) if resp.ok else []):
                    b = row.get("accountBudget", {})
                    fim = b.get("approvedEndDateTime")
                    if b.get("status") != "APPROVED" or (fim and fim[:10] < agora):
                        continue          # orçamento antigo ou ainda não aprovado
                    if b.get("approvedSpendingLimitType") == "INFINITE":
                        continue          # sem limite = conta no cartão, não tem saldo
                    limite = float(b.get("adjustedSpendingLimitMicros") or b.get("approvedSpendingLimitMicros") or 0)
                    saldo = (limite - float(b.get("amountServedMicros") or 0)) / 1_000_000
                if saldo is not None and cliente not in SEM_AVISO_SALDO:
                    resp = requests.post(
                        f"https://googleads.googleapis.com/v23/customers/{cid}/googleAds:search",
                        headers=headers,
                        json={"query": "SELECT metrics.cost_micros FROM customer WHERE segments.date DURING LAST_7_DAYS"},
                        timeout=30,
                    )
                    gasto_7d = sum(float(r.get("metrics", {}).get("costMicros", 0))
                                   for r in (resp.json().get("results", []) if resp.ok else [])) / 1_000_000
                    media = gasto_7d / 7
                    print(f"  Google saldo {cliente}: {saldo:.2f} | média/dia {media:.2f}")
                    if cliente in DIAS_MINIMOS_CLIENTE:
                        baixo = saldo < media * DIAS_MINIMOS_CLIENTE[cliente]
                    else:
                        baixo = saldo < SALDO_MINIMO_CLIENTE.get(cliente, SALDO_MINIMO)
                    if media > 0 and baixo:
                        dias = max(saldo, 0) / media
                        alertas.append((
                            cliente, "Google Ads",
                            f"saldo/limite da conta acabando — restam {brl(max(saldo, 0))}, dá para ~{dias:.0f} dia(s) "
                            f"no ritmo atual ({brl(media)}/dia)",
                            cid
                        ))
            except Exception as e:
                print(f"  Google saldo erro {cid}: {e}")

    return alertas


# ─── TikTok — gasto zero como proxy ───────────────────────────────────────────

def verificar_tiktok(yesterday):
    """TikTok não expõe status de conta — usa gasto zero como proxy."""
    todas_contas = [a for contas in TIKTOK_ACCOUNTS.values() for a in contas]
    try:
        resp = requests.get(
            "https://connectors.windsor.ai/tiktok",
            params={
                "api_key":   WINDSOR_API_KEY,
                "fields":    "account_id,spend",
                "date_from": yesterday,
                "date_to":   yesterday,
                "accounts":  ",".join(todas_contas),
            },
            timeout=60,
        )
        rows = resp.json()
        if isinstance(rows, dict):
            rows = rows.get("data", [])
    except Exception as e:
        print(f"  TikTok erro: {e}")
        FALHAS.append("TikTok Ads")
        return []
    if not resp.ok:
        FALHAS.append(f"TikTok Ads (Windsor respondeu {resp.status_code})")
        return []

    alertas = []
    for cliente, contas in TIKTOK_ACCOUNTS.items():
        account_set  = set(str(a) for a in contas)
        rows_cliente = [r for r in rows if str(r.get("account_id", "")) in account_set]
        total_spend  = sum(float(r.get("spend") or 0) for r in rows_cliente)
        if rows_cliente and total_spend == 0:
            alertas.append((cliente, "TikTok Ads", "sem gasto ontem (possível verba esgotada)", contas[0]))

    return alertas


# ─── Monta mensagem por problema ──────────────────────────────────────────────

def montar_mensagem(cliente, plataforma, descricao, account_id, data_fmt):
    emoji = {"Meta Ads": "📣", "Google Ads": "🔍", "TikTok Ads": "🎵"}.get(plataforma, "⚠️")
    return (
        f"{emoji} *Alerta de conta — {cliente}*\n"
        f"\n"
        f"Plataforma: *{plataforma}*\n"
        f"Problema: *{descricao}*\n"
        f"Conta ID: `{account_id}`\n"
        f"\n"
        f"_Verificado em {data_fmt}. Por favor confirme no gerenciador de anúncios._"
    )


# ─── Main ─────────────────────────────────────────────────────────────────────

def run():
    yesterday_fmt = (date.today() - timedelta(days=1)).strftime("%d/%m/%Y")
    today_fmt     = date.today().strftime("%d/%m/%Y")
    yesterday     = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    print(f"Verificando alertas de conta — {today_fmt}")

    alertas  = []
    alertas += verificar_meta()
    alertas += verificar_google()
    alertas += verificar_tiktok(yesterday)

    if FALHAS:
        # não dá para dizer "tudo OK" sem ter conseguido olhar: avisa a equipe uma vez
        msg = ("⚠️ *Alertas de conta — não consegui verificar*\n\n"
               + "\n".join(f"• {f}" for f in FALHAS)
               + f"\n\n_{today_fmt}. As contas dessas plataformas ficaram sem checagem hoje._")
        print(msg)
        send_whatsapp(msg)
    if not alertas:
        print("Nenhum problema encontrado" + (" nas plataformas que responderam." if FALHAS else " -- tudo OK!"))
        return

    print(f"{len(alertas)} problema(s) encontrado(s)")

    for cliente, plataforma, descricao, account_id in alertas:
        msg = montar_mensagem(cliente, plataforma, descricao, account_id, today_fmt)
        print(f"  Enviando alerta: {cliente} / {plataforma}")
        print(msg)
        send_whatsapp(msg)

    print("Alertas enviados.")


if __name__ == "__main__":
    try:
        run()
    except Exception as e:
        print(f"ERRO CRÍTICO: {e}")
        import traceback
        traceback.print_exc()
    import sys
    sys.exit(0)
