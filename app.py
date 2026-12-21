import hmac
import json
import re
import os
import time
import threading
import unicodedata
import requests
from flask import Flask, request, jsonify
from portal_ativa import bridge
from fila_portal import PortalQueue

app = Flask(__name__)

# ==========================================================
# 1. CREDENCIAIS OMIE (somente variaveis de ambiente no Render)
# ==========================================================
# Nunca coloque chave ou segredo como valor padrao: este repositorio e publico.
def _credencial(nome):
    valor = os.environ.get(nome, "").strip()
    if not valor:
        raise RuntimeError(
            f"Variavel de ambiente {nome} nao configurada. "
            "Cadastre em Render > Environment antes de iniciar o servico."
        )
    return valor


APP_KEY_ORIGEM     = _credencial("APP_KEY_ORIGEM")
APP_SECRET_ORIGEM  = _credencial("APP_SECRET_ORIGEM")
APP_KEY_DESTINO    = _credencial("APP_KEY_DESTINO")
APP_SECRET_DESTINO = _credencial("APP_SECRET_DESTINO")

OMIE_PEDIDO_URL  = "https://app.omie.com.br/api/v1/produtos/pedido/"
OMIE_CLIENTE_URL = "https://app.omie.com.br/api/v1/geral/clientes/"
OMIE_PRODUTO_URL = "https://app.omie.com.br/api/v1/geral/produtos/"
OMIE_VENDEDOR_URL = "https://app.omie.com.br/api/v1/geral/vendedores/"

# ==========================================================
# 2. CONFIGURACOES
# ==========================================================
ETAPAS_GATILHO       = {"10", "00"}  # 00 = codigo interno da Omie para Pedido de Venda (etapa 10)
ETAPA_ENTRADA_DESTINO = "10"
CATEGORIA_PADRAO      = os.environ.get("CATEGORIA_PADRAO", "1.01.02")
CONTA_CORRENTE_PADRAO = int(os.environ.get("CONTA_CORRENTE_PADRAO", "6760726795"))
CODIGO_PARCELA_PADRAO = os.environ.get("CODIGO_PARCELA_PADRAO", "000")
COOLDOWN_PEDIDO       = int(os.environ.get("COOLDOWN_PEDIDO", "300"))
ESTADOS_PERMITIDOS    = {"ES", "MG"} & {uf.strip().upper() for uf in os.environ.get("ESTADOS_PERMITIDOS", "ES,MG").split(",")}


def _compactar_nome(texto):
    # Maiusculas sem acento, espaco ou pontuacao: "Max Mix Ltda." -> "MAXMIXLTDA"
    texto = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Z0-9]", "", texto.upper())


# Clientes ES/MG que nao devem ser replicados para a 004 (busca no nome fantasia e na razao social).
CLIENTES_EXCLUIDOS = tuple(filter(None, (
    _compactar_nome(nome) for nome in os.environ.get("CLIENTES_EXCLUIDOS", "MAXMIX,ESTOK,VIVARA,CIELLE").split(",")
)))


def cliente_excluido(cliente):
    """Retorna o nome da lista de exclusao encontrado no cadastro do cliente, ou None."""
    nomes = " ".join(str(cliente.get(campo) or "") for campo in ("nome_fantasia", "razao_social"))
    compacto = _compactar_nome(nomes)
    return next((nome for nome in CLIENTES_EXCLUIDOS if nome in compacto), None)

# ==========================================================
# 3. CONTROLE ANTI-LOOP
# ==========================================================
_pedidos_em_processamento = set()
_pedidos_ultimo_processo  = {}
_lock = threading.Lock()
_transfer_lock = threading.Lock()
_omie_lock = threading.Lock()
_omie_last_call = 0.0
_omie_read_calls = {}
_omie_bloqueio_ate = 0.0  # time.monotonic() ate o fim do bloqueio informado pela Omie
PEDIDO_INEXISTENTE = re.compile(r"Pedido n[aã]o cadastrado", re.I)

# Cache de produtos em memoria: SKU -> codigo_produto da ATIVA
# Preenchido na primeira vez que cada SKU e consultado.
_cache_produtos = {}
_cache_referencias = {}
_cache_clientes = {}  # codigo_cliente_omie -> dict completo do cliente

# ==========================================================
# 3B. TOMBSTONE — pedidos ja transferidos nao sao recriados
# ==========================================================
# Carregado de PEDIDOS_BLOQUEADOS (env, permanente) + arquivo em disco
# (duravel enquanto o disco do Render persistir).
# Depois de transferido, o pedido entra aqui e nunca mais e recriado,
# mesmo que seja excluido da 004 e o webhook chegue novamente.
_pedidos_confirmados: set = set()
_confirmados_lock = threading.Lock()
CONFIRMADOS_FILE = os.environ.get("CONFIRMADOS_FILE", "pedidos_confirmados.json")


def _carregar_confirmados():
    env_bloqueados = {
        int(x.strip()) for x in os.environ.get("PEDIDOS_BLOQUEADOS", "").split(",")
        if x.strip().isdigit()
    }
    disco: set = set()
    try:
        with open(CONFIRMADOS_FILE) as f:
            disco = {int(x) for x in json.load(f) if str(x).isdigit()}
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"Tombstone: erro ao carregar arquivo: {e}")
    with _confirmados_lock:
        _pedidos_confirmados.update(env_bloqueados | disco)
    total = len(_pedidos_confirmados)
    if total:
        print(f"Tombstone: {total} pedido(s) bloqueado(s) "
              f"(env={len(env_bloqueados)}, disco={len(disco)}).")


def _salvar_confirmados():
    try:
        with _confirmados_lock:
            dados = sorted(_pedidos_confirmados)
        with open(CONFIRMADOS_FILE, "w") as f:
            json.dump(dados, f)
    except Exception as e:
        print(f"Tombstone: erro ao salvar: {e}")


def marcar_pedido_confirmado(codigo_pedido: int):
    with _confirmados_lock:
        _pedidos_confirmados.add(int(codigo_pedido))
    _salvar_confirmados()


_carregar_confirmados()


# ==========================================================
# 4. HELPER OMIE
# ==========================================================
def bloqueio_restante():
    """Segundos que faltam no bloqueio da Omie registrado por este processo."""
    return max(0.0, _omie_bloqueio_ate - time.monotonic())


def chamar_omie(url, call, app_key, app_secret, param):
    payload = {"call": call, "app_key": app_key, "app_secret": app_secret, "param": [param]}
    global _omie_last_call, _omie_bloqueio_ate
    restante = bloqueio_restante()
    if restante:
        # Insistir durante o bloqueio prolonga o bloqueio. Nao chama a Omie ate o prazo acabar.
        return {"faultstring": f"API Omie bloqueada por consumo indevido. Nova tentativa em {int(restante) + 1} segundos (pausa local)."}
    try:
        # Serialize this service's API traffic; identical reads wait 30 seconds.
        read_key = (url, call, app_key, json.dumps(param, sort_keys=True)) if call.startswith(("Consultar", "Listar")) else None
        with _omie_lock:
            now = time.monotonic()
            wait = max(0, 1.1 - (now - _omie_last_call))
            if read_key in _omie_read_calls:
                wait = max(wait, 30 - (now - _omie_read_calls[read_key]))
            if wait:
                time.sleep(wait)
            called_at = time.monotonic()
            _omie_last_call = called_at
            if read_key is not None:
                _omie_read_calls[read_key] = called_at
            if len(_omie_read_calls) > 5000:
                expired = [k for k, at in _omie_read_calls.items() if called_at - at > 60]
                for k in expired:
                    _omie_read_calls.pop(k, None)
            resp = requests.post(url, json=payload, timeout=60).json()
    except Exception as e:
        print(f"Falha de rede em {call}: {e}")
        return {"faultstring": str(e)}
    fault = str(resp.get("faultstring", "")) if isinstance(resp, dict) else ""
    if "MISUSE_API_PROCESS" in str(resp) or "API bloqueada" in fault:
        segundos = re.search(r"(\d+)\s*segundos", fault)
        espera = (int(segundos.group(1)) if segundos else 1800) + 30
        with _omie_lock:
            _omie_bloqueio_ate = max(_omie_bloqueio_ate, time.monotonic() + espera)
        print(f"!!! API OMIE BLOQUEADA em {call}: {fault} Chamadas suspensas por {espera} segundos.")
    elif "REDUNDANT" in str(resp):
        print(f"Consumo redundante em {call}. Aguarde antes de repetir.")
    return resp


# ==========================================================
# 5. CLIENTE (FRI -> ATIVA)
# ==========================================================
def consultar_cliente_origem(codigo_cliente_origem):
    """Le o cadastro do cliente na FRI. Usa cache para evitar chamadas repetidas."""
    codigo_cliente_origem = int(codigo_cliente_origem)
    if codigo_cliente_origem in _cache_clientes:
        return _cache_clientes[codigo_cliente_origem]
    cli = chamar_omie(OMIE_CLIENTE_URL, "ConsultarCliente",
                      APP_KEY_ORIGEM, APP_SECRET_ORIGEM,
                      {"codigo_cliente_omie": codigo_cliente_origem}) or {}
    if cli and not cli.get("faultstring"):
        _cache_clientes[codigo_cliente_origem] = cli
    return cli


def espelhar_cliente_destino(cli):
    """
    Recebe o cadastro ja lido da FRI e cria/atualiza no CNPJ 004.
    Se o CNPJ ja existir com outro codigo de integracao, busca o ID existente.
    Retorna o codigo_cliente_omie do destino.
    """
    cnpj_cpf = cli.get("cnpj_cpf")
    if not cnpj_cpf:
        print("Cliente sem CNPJ/CPF. Abortando.")
        return None

    cnpj_limpo = "".join(filter(str.isalnum, cnpj_cpf))
    cod_int    = f"FRI-{cnpj_limpo}"

    campos = [
        "razao_social", "nome_fantasia", "cnpj_cpf", "email",
        "telefone1_ddd", "telefone1_numero",
        "endereco", "endereco_numero", "complemento", "bairro",
        "cidade", "estado", "cep", "cidade_ibge", "codigo_pais",
        "inscricao_estadual", "inscricao_municipal",
        "pessoa_fisica", "optante_simples_nacional",
        "contribuinte", "produtor_rural",
    ]
    upsert = {"codigo_cliente_integracao": cod_int}
    for c in campos:
        if cli.get(c) not in (None, ""):
            upsert[c] = cli[c]

    res = chamar_omie(OMIE_CLIENTE_URL, "UpsertCliente",
                      APP_KEY_DESTINO, APP_SECRET_DESTINO, upsert)

    id_destino = res.get("codigo_cliente_omie")
    if id_destino:
        print(f"Cliente espelhado na ATIVA. ID: {id_destino}")
        return id_destino

    # UpsertCliente falhou — pode ser CNPJ ja cadastrado com outro cod. integracao.
    # Tenta buscar o cliente pelo CNPJ diretamente.
    fault = res.get("faultstring", "")
    if "já cadastrado" in fault or "ja cadastrado" in fault.lower():
        print(f"Cliente ja existe na ATIVA com outro codigo de integracao. Buscando por CNPJ...")
        busca = chamar_omie(
            OMIE_CLIENTE_URL, "ListarClientes",
            APP_KEY_DESTINO, APP_SECRET_DESTINO,
            {"pagina": 1, "registros_por_pagina": 5,
             "clientesFiltro": {"cnpj_cpf": cnpj_limpo}}
        )
        clientes = busca.get("clientes_cadastro", [])
        if clientes:
            id_destino = clientes[0].get("codigo_cliente_omie")
            print(f"Cliente encontrado na ATIVA por CNPJ. ID: {id_destino}")
            return id_destino

    print(f"UpsertCliente falhou: {res}")
    return None


# ==========================================================
# 6. RESOLVER PRODUTO NA ATIVA (cache por SKU)
# ==========================================================
def resolver_produto_ativa(sku):
    sku = str(sku).strip()
    if sku in _cache_produtos:
        return _cache_produtos[sku]

    # Busca produto pelo codigo (SKU) via ConsultarProduto na ATIVA
    resp = chamar_omie(OMIE_PRODUTO_URL, "ConsultarProduto",
                       APP_KEY_DESTINO, APP_SECRET_DESTINO,
                       {"codigo": sku})
    cod = resp.get("codigo_produto")
    if cod:
        _cache_produtos[sku] = cod
        print(f"Produto SKU {sku} -> ID ATIVA {cod}")
        return cod

    # Nao encontrado na ATIVA — tenta buscar na FRI e replicar
    print(f"SKU {sku} nao encontrado na ATIVA. Buscando na FRI para replicar...")
    prod_fri = chamar_omie(OMIE_PRODUTO_URL, "ConsultarProduto",
                           APP_KEY_ORIGEM, APP_SECRET_ORIGEM,
                           {"codigo": sku})
    if "faultstring" in prod_fri or not prod_fri.get("codigo_produto"):
        print(f"SKU {sku} tambem nao encontrado na FRI. Nao e possivel replicar.")
        return None

    # Monta payload para replicar o produto na ATIVA
    campos = [
        "codigo", "descricao", "tipoItem", "ncm", "cest", "ean",
        "unidade", "valor_unitario", "peso_liq", "peso_bruto",
        "altura", "largura", "profundidade", "marca", "descr_detalhada",
        "unidade_tributavel", "quantidade_tributavel",
    ]
    payload_prod = {}
    for c in campos:
        if prod_fri.get(c) not in (None, "", 0):
            payload_prod[c] = prod_fri[c]

    # Familia LENVIE no CNPJ 004
    if prod_fri.get("codigo_familia"):
        payload_prod["codigo_familia"] = 7243824999

    payload_prod["codigo_produto_integracao"] = sku
    payload_prod["origem_mercadoria"] = (
        prod_fri.get("recomendacoes_fiscais", {}).get("origem_mercadoria", "0")
    )

    res_upsert = chamar_omie(OMIE_PRODUTO_URL, "UpsertProduto",
                             APP_KEY_DESTINO, APP_SECRET_DESTINO, payload_prod)
    cod_novo = res_upsert.get("codigo_produto")
    if cod_novo:
        _cache_produtos[sku] = cod_novo
        print(f"SKU {sku} replicado automaticamente na ATIVA. ID: {cod_novo}")
        return cod_novo

    print(f"Falha ao replicar SKU {sku} na ATIVA: {res_upsert.get('faultstring', res_upsert)}")
    return None


# ==========================================================
# 7. IDEMPOTENCIA
# ==========================================================
def pedido_existente_na_ativa(codigo_integracao, exigir_resposta=False):
    resp = chamar_omie(OMIE_PEDIDO_URL, "ConsultarPedido",
                       APP_KEY_DESTINO, APP_SECRET_DESTINO,
                       {"codigo_pedido_integracao": codigo_integracao})
    pedido = resp.get("pedido_venda_produto", resp).get("cabecalho")
    if exigir_resposta and not pedido:
        falha = str(resp.get("faultstring") or "")
        ausencia = re.search(r"\bpedido\b.*\bn[ãa]o (?:encontrad[oa]|cadastrad[oa]|existe|localizad[oa])", falha, re.I)
        if not ausencia or re.search(r"REDUNDANT|MISUSE_API_PROCESS|bloquead[ao]|limite", falha, re.I):
            raise ValueError("Nao foi possivel confirmar a ausencia na 004. Nenhuma inclusao foi solicitada.")
    if exigir_resposta and pedido and (
        str(pedido.get("codigo_pedido_integracao")) != codigo_integracao or not pedido.get("codigo_pedido")
    ):
        raise ValueError("A Omie 004 retornou outro pedido. Nenhuma inclusao foi solicitada.")
    return pedido


# ==========================================================
# 8. TRANSFERENCIA DO PEDIDO
# ==========================================================
def consultar_referencia(url, chamada, key, secret, parametros, aceitar_vazio=False):
    # chamar_omie already enforces the interval across all service calls.
    resposta = chamar_omie(url, chamada, key, secret, parametros)
    falha = resposta.get("faultstring")
    if aceitar_vazio and falha and re.fullmatch(
        r"(?:ERROR:\s*)?N[aã]o existem registros para a p[aá]gina \[1\][!.]?", falha.strip(), re.I,
    ):
        return {}
    if falha or resposta.get("faultcode") or not resposta:
        raise ValueError(f"{chamada} recusada pela Omie: {falha or 'resposta invalida'}.")
    return resposta


def resolver_referencia(grupo, codigo):
    chave = (grupo, str(codigo))
    agora = time.monotonic()
    cache = _cache_referencias.get(chave)
    if cache and agora < cache[0]:
        return cache[1]

    if grupo == "vendedores":
        origem = consultar_referencia(
            OMIE_VENDEDOR_URL, "ConsultarVendedor", APP_KEY_ORIGEM, APP_SECRET_ORIGEM,
            {"codigo": int(codigo)},
        )
        nome = str(origem.get("nome") or "").strip()
        email = str(origem.get("email") or "").strip().casefold()
        if not nome:
            # Cadastro incompleto na 001 nao impede o pedido: segue sem vendedor.
            print("Vendedor sem nome na 001; pedido segue sem vendedor.")
            _cache_referencias[chave] = (agora + 300, (None, ""))
            return None, ""
        resposta = consultar_referencia(
            OMIE_VENDEDOR_URL, "ListarVendedores", APP_KEY_DESTINO, APP_SECRET_DESTINO,
            {"pagina": 1, "registros_por_pagina": 100, "filtrar_por_nome": nome},
            aceitar_vazio=True,
        )
        candidatos = [
            v["codigo"] for v in resposta.get("cadastro", [])
            if v.get("codigo") and v.get("inativo") != "S"
            and str(v.get("nome") or "").strip().casefold() == nome.casefold()
            and (not email or str(v.get("email") or "").strip().casefold() == email)
        ]
    else:
        origem = consultar_referencia(
            OMIE_CLIENTE_URL, "ConsultarCliente", APP_KEY_ORIGEM, APP_SECRET_ORIGEM,
            {"codigo_cliente_omie": int(codigo)},
        )
        nome = str(origem.get("razao_social") or origem.get("nome_fantasia") or "").strip()
        documento = re.sub(r"[^A-Za-z0-9]", "", str(origem.get("cnpj_cpf") or ""))
        if not documento:
            # Sem CNPJ/CPF nao ha como achar o cadastro na 004: segue sem transportadora,
            # com o nome nas observacoes do pedido.
            print("Transportadora sem CNPJ/CPF na 001; pedido segue sem transportadora.")
            _cache_referencias[chave] = (agora + 300, (None, nome))
            return None, nome
        resposta = consultar_referencia(
            OMIE_CLIENTE_URL, "ListarClientes", APP_KEY_DESTINO, APP_SECRET_DESTINO,
            {"pagina": 1, "registros_por_pagina": 100, "clientesFiltro": {"cnpj_cpf": documento}},
            aceitar_vazio=True,
        )
        candidatos = [
            c["codigo_cliente_omie"] for c in resposta.get("clientes_cadastro", [])
            if c.get("codigo_cliente_omie") and c.get("inativo") != "S"
            and re.sub(r"[^A-Za-z0-9]", "", str(c.get("cnpj_cpf") or "")).upper() == documento.upper()
        ]

    resultado = (candidatos[0] if len(candidatos) == 1 and int(resposta.get("total_de_paginas") or 1) == 1 else None, nome)
    _cache_referencias[chave] = (agora + (3600 if resultado[0] else 300), resultado)
    return resultado


def mapear_cadastro(pedido, bloco, campo, mapa, grupo, rotulo):
    origem = bloco.get(campo)
    mapear_campo(bloco, campo, mapa, grupo)
    if not origem or campo in bloco:
        return
    destino, nome = resolver_referencia(grupo, origem)
    if destino:
        bloco[campo] = destino
        return
    if nome:
        observacoes = pedido.setdefault("observacoes", {})
        nota = f"{rotulo} na 001: {nome}"
        existente = observacoes.get("obs_venda") or ""
        observacoes["obs_venda"] = f"{existente} | {nota}" if existente else nota
    print(f"{rotulo} da 001 sem correspondencia unica na 004.")


def mapear_campo(bloco, campo, mapa, grupo):
    codigo_origem = bloco.pop(campo, None)
    codigo_destino = mapa.get(grupo, {}).get(str(codigo_origem))
    if codigo_destino is not None:
        bloco[campo] = codigo_destino


def limpar_observacao_lote(texto):
    if not isinstance(texto, str):
        return texto
    data = r"[0-9]{1,2}[-/][0-9]{1,2}[-/][0-9]{2,4}"
    formato_lote = re.compile(rf"L[0-9][A-Z0-9.-]*\s+{data}\s+{data}", re.I)
    rotulo_lote = re.compile(
        r"^(?:lote|validade|fabrica[çc][ãa]o|data de validade|data de fabrica[çc][ãa]o)\s*[:=]",
        re.I,
    )
    linhas = []
    for linha in texto.splitlines(keepends=True):
        partes = re.split(r"\s*\|\s*", linha.rstrip("\r\n"))
        restantes = [parte for parte in partes
                     if not formato_lote.fullmatch(parte.strip()) and not rotulo_lote.match(parte.strip())]
        if len(restantes) == len(partes):
            linhas.append(linha)
        elif any(parte.strip() for parte in restantes):
            linhas.append(" | ".join(restantes) + linha[len(linha.rstrip("\r\n")):])
    return "".join(linhas)


def retirar_lote_do_item(item):
    item.pop("rastreabilidade", None)
    item.pop("lote_validade", None)
    observacao = item.get("observacao")
    for bloco in (item, observacao):
        if not isinstance(bloco, dict) or "obs_item" not in bloco:
            continue
        valor = bloco["obs_item"]
        if isinstance(valor, dict):
            valor = {campo: texto for campo, texto in valor.items() if campo not in {
                "codigo_lote", "lote", "validade", "fabricacao", "data_validade",
                "data_fabricacao", "numeroLote", "dataValidadeLote", "dataFabricacaoLote",
            }}
        else:
            valor = limpar_observacao_lote(valor)
        if valor:
            bloco["obs_item"] = valor
        else:
            bloco.pop("obs_item", None)
    if isinstance(observacao, dict) and not observacao:
        item.pop("observacao", None)


def preparar_dados_destino(pedido, mapa):
    cab = pedido["cabecalho"]
    codigo_parcela = str(cab.get("codigo_parcela") or "").strip()
    parcelas = (pedido.pop("lista_parcelas", None) or {}).get("parcela") or []
    codigo_mapeado = mapa.get("parcelas", {}).get(codigo_parcela)

    if parcelas:
        campos = (
            "numero_parcela", "valor", "percentual", "data_vencimento", "quantidade_dias",
            "tipo_documento", "meio_pagamento", "descr_meio_pagamento", "nsu",
            "nao_gerar_boleto", "parcela_adiantamento", "bandeira", "cnpj_fin",
        )
        parcelas_destino = []
        for parcela in parcelas:
            destino = {campo: parcela[campo] for campo in campos if parcela.get(campo) not in (None, "")}
            if destino.get("parcela_adiantamento") == "S":
                for campo, grupo in (("categoria_adiantamento", "categorias"), ("conta_corrente_adiantamento", "contas_correntes")):
                    codigo = mapa.get(grupo, {}).get(str(parcela.get(campo)))
                    if codigo is None:
                        raise ValueError(f"Parcela de adiantamento sem de-para de {grupo}.")
                    destino[campo] = codigo
            if not destino.get("numero_parcela") or not (
                destino.get("data_vencimento") or "quantidade_dias" in destino
            ) or not ("valor" in destino or "percentual" in destino):
                raise ValueError("Parcela sem numero, vencimento ou valor/percentual na 001.")
            parcelas_destino.append(destino)
        if len({p["numero_parcela"] for p in parcelas_destino}) != len(parcelas_destino):
            raise ValueError("Numeros de parcela repetidos na 001.")
        if cab.get("qtde_parcelas") and int(cab["qtde_parcelas"]) != len(parcelas_destino):
            raise ValueError("Quantidade de parcelas difere da lista retornada pela 001.")
        cab["codigo_parcela"] = "999"
        cab["qtde_parcelas"] = len(parcelas_destino)
        pedido["lista_parcelas"] = {"parcela": parcelas_destino}
    elif codigo_mapeado is not None and str(codigo_mapeado) != "999":
        cab["codigo_parcela"] = str(codigo_mapeado)
    elif codigo_parcela == "000" and str(cab.get("qtde_parcelas") or "1") == "1" and CODIGO_PARCELA_PADRAO == "000":
        cab["codigo_parcela"] = "000"
        cab["qtde_parcelas"] = 1
    else:
        raise ValueError("Condicao de pagamento sem parcelas na 001 ou de-para para a 004.")

    mapear_campo(cab, "codigo_cenario_impostos", mapa, "cenarios_fiscais")
    frete = pedido.get("frete")
    if not isinstance(frete, dict):
        frete = {}
    codigo_transportadora = cab.pop("codigo_transportadora", None)
    if codigo_transportadora and not frete.get("codigo_transportadora"):
        frete["codigo_transportadora"] = codigo_transportadora
    mapear_cadastro(pedido, frete, "codigo_transportadora", mapa, "transportadoras", "Transportadora")
    for campo in ("codigo_transportadora_integracao", "quantidade_volumes", "especie_volumes"):
        frete.pop(campo, None)
    if frete:
        pedido["frete"] = frete
    else:
        pedido.pop("frete", None)

    adicionais = pedido.get("informacoes_adicionais")
    if not isinstance(adicionais, dict):
        adicionais = {}
    for campo, grupo in (
        ("codigo_categoria", "categorias"), ("codigo_conta_corrente", "contas_correntes"),
        ("codProj", "projetos"),
    ):
        mapear_campo(adicionais, campo, mapa, grupo)
    mapear_cadastro(pedido, adicionais, "codVend", mapa, "vendedores", "Vendedor")
    adicionais.setdefault("codigo_categoria", CATEGORIA_PADRAO)
    adicionais.setdefault("codigo_conta_corrente", CONTA_CORRENTE_PADRAO)
    pedido["informacoes_adicionais"] = adicionais

    departamentos = pedido.pop("departamentos", None) or []
    for departamento in departamentos:
        mapear_campo(departamento, "cCodDepto", mapa, "departamentos")
    # Mantem o rateio completo apenas quando todos os departamentos tem equivalente.
    if departamentos and all(departamento.get("cCodDepto") for departamento in departamentos):
        pedido["departamentos"] = departamentos

    for item in pedido.get("det", []):
        inf = item.get("inf_adic") or {}
        for campo, grupo in (
            ("codigo_local_estoque", "locais_estoque"),
            ("codigo_cenario_impostos_item", "cenarios_fiscais"),
            ("codigo_categoria_item", "categorias"),
        ):
            if campo in inf and inf[campo]:
                mapear_campo(inf, campo, mapa, grupo)
                if campo == "codigo_categoria_item":
                    inf.setdefault(campo, CATEGORIA_PADRAO)


def transferir_pedido_omie(codigo_pedido_origem, audit=None, reenvio=False):
    with _transfer_lock:
        return _transferir_pedido_omie(codigo_pedido_origem, audit, reenvio)


def _transferir_pedido_omie(codigo_pedido_origem, audit=None, reenvio=False):
    if audit is None:
        audit = {}
    audit["detail"] = "A Omie nao confirmou a integracao."
    # 8.1 Consulta na FRI
    bruto = chamar_omie(OMIE_PEDIDO_URL, "ConsultarPedido",
                        APP_KEY_ORIGEM, APP_SECRET_ORIGEM,
                        {"codigo_pedido": codigo_pedido_origem})
    if "faultstring" in bruto:
        audit["detail"] = f"Consulta na 001: {bruto['faultstring']}"
        if PEDIDO_INEXISTENTE.search(str(bruto["faultstring"])):
            # Pedido excluido ou de outra empresa: repetir nao resolve e so consome a cota da Omie.
            print(f"Pedido {codigo_pedido_origem} nao existe na 001. Evento descartado, sem nova tentativa.")
            return "inexistente"
        print(f"Erro ao consultar pedido: {bruto['faultstring']}")
        return "erro"

    pedido = bruto.get("pedido_venda_produto", bruto)
    if "cabecalho" not in pedido:
        print("Pedido sem [cabecalho].")
        return "erro"

    cab = pedido["cabecalho"]
    audit["number"] = cab.get("numero_pedido")
    if str(cab.get("etapa", "")).strip() not in ETAPAS_GATILHO:
        audit["detail"] = "Pedido fora da etapa 10/00 na 001."
        return "ignorado_etapa"

    # Confirma a UF pelo cliente do pedido na origem, mesmo sem idCliente no evento.
    id_cliente_origem = cab.get("codigo_cliente")
    if not id_cliente_origem:
        print("Pedido sem codigo do cliente na origem.")
        return "erro"
    cli = consultar_cliente_origem(id_cliente_origem)
    if not cli or cli.get("faultstring"):
        print("Falha ao consultar cliente na origem.")
        return "erro"
    estado = str(cli.get("estado") or "").strip().upper()
    nome = str(cli.get("nome_fantasia") or "").strip() or str(cli.get("razao_social") or "").strip()
    numero_001 = cab.get("numero_pedido") or "(numero indisponivel)"
    identificacao = f"Pedido 001 {numero_001} | Cliente: {nome or '(nome indisponivel)'} | UF: {estado}"
    if estado not in ESTADOS_PERMITIDOS:
        audit["detail"] = "UF fora da lista ES/MG."
        print(f"{identificacao} | Ignorado: UF fora da lista.")
        return "ignorado_estado"

    excluido = cliente_excluido(cli)
    if excluido:
        audit["detail"] = f"Cliente na lista de exclusao ({excluido})."
        print(f"{identificacao} | Ignorado: cliente na lista de exclusao ({excluido}).")
        return "ignorado_cliente"

    if not pedido.get("det"):
        audit["detail"] = "Pedido ainda sem itens na 001."
        print(f"{identificacao} | Aguardando itens.")
        return "aguardando_itens"

    cod_int = cab.get("codigo_pedido_integracao") or str(codigo_pedido_origem)
    cod_int_destino = f"{cod_int}-ATIVA"

    # Tombstone: pedido ja foi transferido anteriormente.
    # Se foi excluido da 004, permanece excluido — nao recriar.
    with _confirmados_lock:
        no_tombstone = int(codigo_pedido_origem) in _pedidos_confirmados
    if no_tombstone:
        audit["detail"] = "Pedido ja transferido anteriormente. Replicacao permanentemente bloqueada."
        print(f"{identificacao} | Tombstone ativo: recriacao bloqueada.")
        return "ja_confirmado"

    try:
        pedido_existente = pedido_existente_na_ativa(cod_int_destino, exigir_resposta=True)
    except ValueError as erro:
        audit["detail"] = str(erro)
        return "erro"
    if pedido_existente:
        numero_004 = pedido_existente.get("numero_pedido")
        destino = f"Pedido 004 {numero_004}" if numero_004 else "Pedido na 004"
        audit.update(destination=numero_004, detail="Pedido ja existente na 004.")
        print(f"{identificacao} | {destino} ja existe.")
        return "ja_existe"

    # A durable portal decision is mandatory for both webhooks and manual retries.
    try:
        policy = bridge("guard", {"order_id": str(codigo_pedido_origem)}, timeout=10)
    except (requests.RequestException, ValueError):
        audit["detail"] = "Protecao de replicacao indisponivel. Nenhum pedido foi criado."
        return "erro"
    if not isinstance(policy, dict) or policy.get("allow_create") is not True:
        audit["detail"] = policy.get("detail", "Replicacao bloqueada: seguir pela 001.") if isinstance(policy, dict) else "Protecao de replicacao sem resposta. Nenhum pedido foi criado."
        return "seguir_001" if isinstance(policy, dict) and policy.get("keep_source") else "erro"

    try:
        mapa = json.loads(os.environ.get("OMIE_DE_PARA_004", "{}"))
        if not isinstance(mapa, dict) or not all(isinstance(grupo, dict) for grupo in mapa.values()):
            raise ValueError("OMIE_DE_PARA_004 precisa conter grupos de codigos origem/destino.")
        preparar_dados_destino(pedido, mapa)
    except (ValueError, TypeError, AttributeError) as erro:
        audit["detail"] = f"Dados de destino: {erro}"
        print(f"{identificacao} | Dados de destino inconsistentes: {erro}")
        return "erro"

    print(f"{identificacao} | Iniciando replicacao para a 004.")

    id_cliente_destino = espelhar_cliente_destino(cli)
    if not id_cliente_destino:
        audit["detail"] = "Nao foi possivel espelhar o cliente na 004."
        print(f"{identificacao} | Nao foi possivel espelhar o cliente.")
        return "erro"

    # 8.4 Ajusta cabecalho
    cab["codigo_cliente"]            = id_cliente_destino
    cab["codigo_pedido_integracao"]  = cod_int_destino
    cab["etapa"]                     = ETAPA_ENTRADA_DESTINO
    cab["origem_pedido"]             = "API"
    cab.pop("codigo_pedido", None)
    cab.pop("numero_pedido", None)
    # numero_pedido_externo (Nº do Pedido do Cliente) sera preenchido
    # com o numero gerado pela 004 logo apos a inclusao.
    cab.pop("numero_pedido_externo", None)

    # 8.5 Itens
    for item in pedido.get("det", []):
        ide = item.get("ide", {})
        ide.pop("codigo_item_pedido", None)
        if not ide.get("codigo_item_integracao"):
            ide["codigo_item_integracao"] = str(ide.get("codigo_item", ""))[:30]

        prod = item.get("produto", {})
        sku  = prod.get("codigo")
        if sku:
            id_prod = resolver_produto_ativa(sku)
            if id_prod:
                prod["codigo_produto"] = id_prod
            else:
                audit["detail"] = f"SKU {sku} sem cadastro correspondente."
                print(f"{identificacao} | SKU {sku} nao resolvido na FRI ou na ATIVA.")
                return "erro"
        prod.pop("valor_total", None)

        # A ATIVA informa os lotes e a validade apos a separacao.
        retirar_lote_do_item(item)

    # 8.6 Remove blocos calculados
    for chave in ("infoCadastro", "total_pedido"):
        pedido.pop(chave, None)

    # 8.7 Inclui na ATIVA
    # Recheck immediately before inclusion: an operator may have chosen 001 while references were loaded.
    try:
        policy = bridge("guard", {"order_id": str(codigo_pedido_origem)}, timeout=10)
    except (requests.RequestException, ValueError):
        audit["detail"] = "Protecao final indisponivel. Nenhum pedido foi criado."
        return "erro"
    if not isinstance(policy, dict) or policy.get("allow_create") is not True:
        audit["detail"] = policy.get("detail", "Replicacao bloqueada: seguir pela 001.") if isinstance(policy, dict) else "Protecao final sem resposta. Nenhum pedido foi criado."
        return "seguir_001" if isinstance(policy, dict) and policy.get("keep_source") else "erro"

    res = chamar_omie(OMIE_PEDIDO_URL, "IncluirPedido",
                      APP_KEY_DESTINO, APP_SECRET_DESTINO, pedido)
    if res.get("codigo_pedido") and not res.get("faultstring"):
        numero_004 = res.get("numero_pedido")
        destino = f"Pedido 004 {numero_004}" if numero_004 else "Pedido na 004"
        audit.update(destination=numero_004, detail="Pedido criado na 004.")
        print(f"{identificacao} | {destino} criado.")

        # Grava o numero gerado pela 004 no campo "Nº do Pedido do Cliente".
        if numero_004 and res.get("codigo_pedido"):
            cab["codigo_pedido"] = res["codigo_pedido"]
            cab["numero_pedido_externo"] = str(numero_004)
            try:
                alt = chamar_omie(OMIE_PEDIDO_URL, "AlterarPedido",
                                  APP_KEY_DESTINO, APP_SECRET_DESTINO, pedido)
                if alt.get("faultstring"):
                    print(f"{identificacao} | Aviso: nao foi possivel gravar Nº Pedido Cliente: {alt['faultstring']}")
                else:
                    print(f"{identificacao} | Nº Pedido Cliente atualizado para {numero_004}.")
            except Exception as e:
                print(f"{identificacao} | Aviso: erro ao atualizar Nº Pedido Cliente: {e}")

        marcar_pedido_confirmado(codigo_pedido_origem)
        return "transferido"

    audit["detail"] = f"IncluirPedido na 004: {res.get('faultstring') or 'resposta sem confirmacao'}"
    print(f"{identificacao} | Erro na 004: {res.get('faultstring') or 'resposta sem confirmacao'}")
    return "erro"


# ==========================================================
# 9. WEBHOOK
# ==========================================================
@app.route('/webhook', methods=['POST'])
@app.route('/webhook/omie', methods=['POST'])
def receber_webhook():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"status": "payload_invalido"}), 400
    if payload.get('ping'):
        return jsonify({"status": "ok"}), 200

    mensagem = payload.get('event')
    if not isinstance(mensagem, dict):
        return jsonify({"status": "payload_invalido"}), 400

    # Eventos de outro aplicativo Omie (ex.: a propria 004) nao sao pedidos da 001.
    app_key_evento = str(payload.get('appKey') or '').strip()
    if app_key_evento and app_key_evento != APP_KEY_ORIGEM:
        print("Evento de outro aplicativo Omie ignorado (a replicacao so le pedidos da 001).")
        return jsonify({"status": "ignorado_outra_empresa"}), 200

    topic = str(payload.get('topic', '')).strip().lower()
    etapa_atual = str(mensagem.get('etapa', '')).strip()
    eh_inclusao = topic in {'vendaproduto.incluida', 'vendaproduto.incluido'}
    if not eh_inclusao and (
        topic != 'vendaproduto.etapaalterada' or etapa_atual not in ETAPAS_GATILHO
    ):
        return jsonify({"status": "ignorado"}), 200

    try:
        codigo_pedido = int(mensagem.get('idPedido') or mensagem.get('codigo_pedido'))
    except (TypeError, ValueError):
        return jsonify({"status": "pedido_invalido"}), 400
    if codigo_pedido <= 0:
        return jsonify({"status": "pedido_invalido"}), 400

    if bloqueio_restante():
        # A Omie reenvia o evento depois; nenhuma chamada e feita durante o bloqueio.
        return jsonify({"status": "api_bloqueada"}), 503

    with _lock:
        if codigo_pedido in _pedidos_em_processamento:
            return jsonify({"status": "em_processamento"}), 200
        ultimo = _pedidos_ultimo_processo.get(codigo_pedido, 0)
        if time.time() - ultimo < COOLDOWN_PEDIDO:
            return jsonify({"status": "cooldown"}), 200
        _pedidos_em_processamento.add(codigo_pedido)

    try:
        if eh_inclusao:
            time.sleep(5)
        print(f"Verificando pedido {codigo_pedido} (etapa {etapa_atual} | {topic})...")
        audit = {}
        status = transferir_pedido_omie(codigo_pedido, audit)
        if status in {"transferido", "ja_existe"}:
            with _lock:
                _pedidos_ultimo_processo[codigo_pedido] = time.time()
    finally:
        with _lock:
            _pedidos_em_processamento.discard(codigo_pedido)

    if status in {"aguardando_itens", "erro", "transferido", "ja_existe"}:
        try:
            bridge("event", {
                **audit, "order_id": str(codigo_pedido),
                "state": "confirmed" if status in {"transferido", "ja_existe"} else "error",
            }, timeout=3)
        except (requests.RequestException, ValueError):
            print("Nao foi possivel publicar a tentativa no portal.")
    if status in {"aguardando_itens", "erro"}:
        return jsonify({"status": status}), 503
    return jsonify({"status": status}), 200


# ==========================================================
# 10. ROTAS AUXILIARES
# ==========================================================
@app.route('/portal/ativa/reenviar', methods=['POST'])
def reenviar_pedido_portal():
    token = os.environ.get("ATIVA_BRIDGE_TOKEN", "").strip()
    enviado = request.headers.get("Authorization", "")
    if not token or not hmac.compare_digest(enviado.encode(), f"Bearer {token}".encode()):
        return jsonify({"detail": "Acesso nao autorizado."}), 401
    body = request.get_json(silent=True)
    codigo = str(body.get("order_id", "")) if isinstance(body, dict) else ""
    if not re.fullmatch(r"[1-9][0-9]{0,17}", codigo):
        return jsonify({"detail": "Pedido invalido."}), 422
    body, status_code = processar_pedido_portal(codigo)
    return jsonify(body), status_code


def processar_pedido_portal(codigo):
    codigo_pedido = int(codigo)
    with _lock:
        if codigo_pedido in _pedidos_em_processamento:
            return {"detail": "Pedido em processamento pelo webhook."}, 409
        if time.time() - _pedidos_ultimo_processo.get(codigo_pedido, 0) < COOLDOWN_PEDIDO:
            return {"detail": "Pedido processado recentemente. Confira na 004."}, 409
        _pedidos_em_processamento.add(codigo_pedido)
    try:
        audit = {}
        status = transferir_pedido_omie(codigo_pedido, audit, reenvio=True)
        if status in {"transferido", "ja_existe"}:
            with _lock:
                _pedidos_ultimo_processo[codigo_pedido] = time.time()
        return {"status": status, **audit}, 200
    finally:
        with _lock:
            _pedidos_em_processamento.discard(codigo_pedido)


_portal_queue = None
_queue_start_lock = threading.Lock()


def start_portal_queue():
    global _portal_queue
    if os.environ.get("ATIVA_QUEUE_ENABLED", "1") == "0":
        return None
    if not os.environ.get("ATIVA_PORTAL_URL", "").strip() or not os.environ.get("ATIVA_BRIDGE_TOKEN", "").strip():
        return None
    with _queue_start_lock:
        if _portal_queue is None:
            _portal_queue = PortalQueue(bridge, processar_pedido_portal)
        _portal_queue.start()
        return _portal_queue


@app.before_request
def ensure_portal_queue():
    # Also supports Render start commands that don't load gunicorn.conf.py.
    start_portal_queue()


@app.route('/portal/ativa/processar-fila', methods=['POST'])
def sinalizar_fila_portal():
    token = os.environ.get("ATIVA_BRIDGE_TOKEN", "").strip()
    if not token or not hmac.compare_digest(request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()):
        return jsonify({"detail": "Acesso nao autorizado."}), 401
    queue = start_portal_queue()
    if queue is None:
        return jsonify({"detail": "Fila automatica sem configuracao."}), 503
    queue.notify()
    return jsonify({"status": "queued", "queue": queue.status()}), 202


@app.route('/tombstone', methods=['GET'])
def listar_tombstone():
    token = os.environ.get("ATIVA_BRIDGE_TOKEN", "").strip()
    if not token or not hmac.compare_digest(
        request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()
    ):
        return jsonify({"detail": "Acesso nao autorizado."}), 401
    with _confirmados_lock:
        lista = sorted(_pedidos_confirmados)
    return jsonify({"total": len(lista), "pedidos_bloqueados": lista}), 200


@app.route('/tombstone/<int:codigo_pedido>', methods=['DELETE'])
def remover_tombstone(codigo_pedido):
    """Remove um pedido do tombstone, permitindo que seja recriado na 004 se necessario."""
    token = os.environ.get("ATIVA_BRIDGE_TOKEN", "").strip()
    if not token or not hmac.compare_digest(
        request.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()
    ):
        return jsonify({"detail": "Acesso nao autorizado."}), 401
    with _confirmados_lock:
        estava = codigo_pedido in _pedidos_confirmados
        _pedidos_confirmados.discard(codigo_pedido)
    if estava:
        _salvar_confirmados()
        print(f"Tombstone: pedido {codigo_pedido} desbloqueado manualmente.")
    return jsonify({
        "status": "removido" if estava else "nao_encontrado",
        "codigo_pedido": codigo_pedido,
    }), 200


@app.route('/', methods=['GET', 'HEAD'])
def home():
    with _confirmados_lock:
        total_tombstone = len(_pedidos_confirmados)
    return jsonify({"status": "online", "replication_policy": "keep-001-v1", "cache_produtos": len(_cache_produtos), "tombstone": total_tombstone, "portal_queue": _portal_queue.status() if _portal_queue else {"running": False}}), 200


@app.route('/categorias', methods=['GET'])
def listar_categorias():
    url  = "https://app.omie.com.br/api/v1/geral/categorias/"
    resp = chamar_omie(url, "ListarCategorias", APP_KEY_DESTINO, APP_SECRET_DESTINO,
                       {"pagina": 1, "registros_por_pagina": 500})
    cats = [{"codigo": c.get("codigo"), "descricao": c.get("descricao")}
            for c in resp.get("categoria_cadastro", [])]
    return jsonify({"total": len(cats), "categorias": cats}), 200


@app.route('/contas', methods=['GET'])
def listar_contas():
    url  = "https://app.omie.com.br/api/v1/geral/contacorrente/"
    resp = chamar_omie(url, "ListarContasCorrentes", APP_KEY_DESTINO, APP_SECRET_DESTINO,
                       {"pagina": 1, "registros_por_pagina": 100})
    contas = resp.get("ListarContasCorrentes", resp.get("conta_corrente_lista", []))
    enxuto = [{"nCodCC": c.get("nCodCC"), "descricao": c.get("descricao")} for c in contas]
    return jsonify({"raw": resp if not enxuto else None, "total": len(enxuto), "contas": enxuto}), 200


if __name__ == '__main__':
    port = int(os.environ.get("PORT", 10000))
    app.run(host='0.0.0.0', port=port)
