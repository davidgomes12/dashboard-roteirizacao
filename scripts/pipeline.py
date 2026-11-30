"""
Pipeline ETL - Indicador de Roteiro 2026
Automatiza todas as transformações descritas no Receita.xlsx
e gera os dados JSON para o dashboard HTML.
"""

import hashlib
import json
import os
import re
import sys
import unicodedata
import warnings
from datetime import datetime

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", category=UserWarning)

# ============================================================
# CONFIGURAÇÃO — lida de config.json (caminhos e parâmetros)
# ============================================================
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # raiz do projeto
ETL_DIR  = os.path.join(BASE_DIR, "ETL")
DADOS_DIR = os.path.join(BASE_DIR, "Dados")

_cfg_path = os.path.join(ETL_DIR, "config.json")
with open(_cfg_path, encoding="utf-8") as _f:
    _cfg = json.load(_f)

def _resolve_path(p):
    """Expande variáveis de ambiente (%USERPROFILE%, etc.) e torna o caminho absoluto."""
    return os.path.abspath(os.path.expandvars(os.path.expanduser(p)))

ESCALA_PATH   = _resolve_path(_cfg["caminhos"]["escala"])
FROTA_PATH    = _resolve_path(_cfg["caminhos"]["frota"])
LEVITARE_PATH = _resolve_path(_cfg["caminhos"]["levitare"])
NF_PATH       = os.path.join(DADOS_DIR, "NF.xlsx")
OCORRENCIAS_PATH = os.path.join(DADOS_DIR, "Ocorrencias.xlsx")
CLIENTES_PATH = os.path.join(DADOS_DIR, "Clientes.xlsx")
DEDICADOS_PATH = os.path.join(DADOS_DIR, "Dedicados.xlsx")
PLANEJADO_PATH = os.path.join(DADOS_DIR, "Planejado.xlsx")
PENDENTE_PATH  = os.path.join(DADOS_DIR, "Pendente.xlsx")
OUTPUT_JSON   = os.path.join(ETL_DIR, "roteiro_data.json")

TRANSPORTADORAS_FILTRO = _cfg["filtros"]["transportadoras"]
# Transportadora da operação Levitare na NF (CD OSASCO) — usada só para a
# quebra geográfica, já que a planilha do Levitare não traz CEP.
TRANSPORTADORAS_LEVITARE = _cfg["filtros"].get("transportadoras_levitare", [])
# Reentregas só contam para as transportadoras monitoradas (Tirolez + Levitare)
TRANSPORTADORAS_REENTREGA = TRANSPORTADORAS_FILTRO + TRANSPORTADORAS_LEVITARE
# A frota própria do Levitare aparece na base como CD OSASCO (mesmo nome do levitare.html)
TRANSP_RENOMEAR        = {"CD OSASCO": "FROTA LEVITARE"}
MOTIVO_REENTREGA       = _cfg["filtros"]["motivo_reentrega"]
UF_FILTRO              = _cfg["filtros"]["uf"]
FATOR_PESO             = _cfg["filtros"]["fator_peso"]
EMPRESA_REENTREGA          = str(_cfg["filtros"]["empresa_reentrega"]).strip()
EMPRESA_REENTREGA_LEVITARE = str(_cfg["filtros"]["empresa_reentrega_levitare"]).strip()
META_OCUPACAO          = _cfg["metas"]["ocupacao"]
META_REAL_KG           = _cfg["metas"]["real_kg"]

# Justificativa de reentrega analisada por faixa de peso (grafia exata da base)
JUST_FORA_HORARIO      = "FORA DE HORARIO"
# Limites das faixas de peso (kg) e seus rótulos de exibição
FAIXAS_PESO_LIMITES    = [20, 50, 100]
FAIXAS_PESO_LABELS     = ["0 a 20 kg", "21 a 50 kg", "51 a 100 kg", "+ 101 kg"]


# ============================================================
# CACHE PARQUET — reutiliza leitura se o arquivo não mudou
# ============================================================
def _read_excel_cached(path, **kwargs):
    """Lê Excel com cache parquet keyed pelo mtime do arquivo.

    Na segunda execução do dia (ou se o arquivo não mudou),
    usa o .parquet e ignora o .xlsx — tipicamente 10× mais rápido.
    """
    key        = hashlib.md5(path.encode()).hexdigest()[:10]
    cache_path = os.path.join(ETL_DIR, f".cache_{key}.parquet")
    meta_path  = cache_path + ".meta"
    mtime      = str(os.path.getmtime(path))

    if os.path.exists(cache_path) and os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as mf:
            if mf.read().strip() == mtime:
                print("      (cache hit — usando .parquet)")
                return pd.read_parquet(cache_path)

    df = pd.read_excel(path, **kwargs)
    try:
        df.to_parquet(cache_path, index=False)
        with open(meta_path, "w", encoding="utf-8") as mf:
            mf.write(mtime)
    except Exception:
        pass  # falha de escrita do cache é não-fatal
    return df


# ============================================================
# VALIDAÇÃO DE SCHEMA
# ============================================================
SCHEMA_ESCALA = {"ID", "DATA", "PESO", "CAPAC.", "CUSTO FRETE", "ENTREGAS",
                 "VEICULO", "FAIXA", "ROTA", "TRANSPORTADORA - MOTORISTA"}
SCHEMA_NF     = {"UF", "TRANSPORTADORA", "DATA  SAÍDA", "COD. CLIENTE", "NFF",
                 "NOME TRANSPORTADORA", "EMPRESA"}
SCHEMA_OCORR  = {"UF", "MOTIVO OCORRÊNCIA", "DOCUMENTO", "DATA INCLUSÃO",
                 "COD. CLIENTE", "DESC JUST OC", "EMPRESA", "TRANSP"}

def _aba_com_colunas(path, esperadas):
    """Primeira aba cujo cabeçalho (linha 1) tem todas as colunas esperadas.

    Protege contra abas extras salvas antes da base (ex.: tabela dinâmica
    na primeira posição). Lê só a 1ª linha de cada aba, então é rápido.
    Sem nenhuma aba compatível, devolve a primeira (o schema acusa o erro).
    """
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True)
    try:
        for ws in wb.worksheets:
            cab = next(ws.iter_rows(max_row=1, values_only=True), ())
            if set(esperadas) <= {str(c).strip() for c in cab if c is not None}:
                return ws.title
        return wb.sheetnames[0]
    finally:
        wb.close()


def _validar_schema(df, esperadas, nome):
    faltando = esperadas - set(df.columns)
    if faltando:
        raise ValueError(
            f"[SCHEMA] {nome}: colunas faltando → {sorted(faltando)}\n"
            f"         Colunas presentes: {sorted(df.columns.tolist())}"
        )


# ============================================================
# HELPERS DE AGREGAÇÃO — evita repetição dos groupby
# ============================================================
_AGG = {
    "peso":     ("PESO_AJUSTADO", "sum"),
    "capac":    ("CAPAC.",        "sum"),
    "frete":    ("CUSTO FRETE",   "sum"),
    "veiculos": ("ID",            "count"),
    "entregas": ("ENTREGAS",      "sum"),
}

def _derive(df):
    """Calcula colunas derivadas após groupby."""
    df["real_kg"]       = np.where(df["peso"] > 0, df["frete"] / df["peso"], 0)
    df["ocupacao"]      = np.where(df["capac"] > 0, df["peso"] / df["capac"] * 100, 0)
    df["media_entregas"] = np.where(df["veiculos"] > 0, df["entregas"] / df["veiculos"], 0)
    df["media_peso"]    = np.where(df["veiculos"] > 0, df["peso"] / df["veiculos"], 0)
    return df

def kpi_grain(df, by):
    """Agrega dados da escala por uma ou mais colunas e calcula KPIs derivados."""
    return _derive(df.groupby(by).agg(**_AGG).reset_index())


def _escala_kpis(df):
    """Retorna dict de KPIs globais a partir de um subconjunto de escala."""
    peso   = float(df["PESO_AJUSTADO"].sum())
    capac  = float(df["CAPAC."].sum())
    frete  = float(df["CUSTO FRETE"].sum())
    return {
        "peso_total":    round(peso, 2),
        "capac_total":   round(capac, 2),
        "frete_total":   round(frete, 2),
        "real_kg_total": round(frete / peso if peso > 0 else 0, 4),
        "ocupacao_total": round(peso / capac * 100 if capac > 0 else 0, 2),
        "qtd_veiculos":  int(len(df)),
        "qtd_entregas":  int(df["ENTREGAS"].sum()),
        "meta_ocupacao": META_OCUPACAO,
        "meta_real_kg":  META_REAL_KG,
    }


def build_escala_aggregations(df_escala):
    """Gera KPIs e agrupamentos padrão para um subconjunto de escala."""
    kpis      = _escala_kpis(df_escala)
    dia_group = _derive(kpi_grain(df_escala, "DIA").sort_values("DIA"))
    mes_group = _derive(kpi_grain(df_escala, "MES_KEY").sort_values("MES_KEY"))
    veic      = kpi_grain(df_escala, "VEICULO")
    veic_dia  = kpi_grain(df_escala, ["DIA", "VEICULO"])
    veic_mes  = kpi_grain(df_escala, ["MES_KEY", "VEICULO"])
    meses     = sorted(df_escala["MES_KEY"].unique().tolist())
    dias      = sorted(df_escala["DIA"].unique().tolist())
    return kpis, dia_group, mes_group, veic, veic_dia, veic_mes, meses, dias


# ============================================================
# LOADERS
# ============================================================
def load_escala():
    print("[1/5] Carregando ESCALA...")
    df = _read_excel_cached(ESCALA_PATH, sheet_name="ESCALA", header=10, usecols="C:R")
    df = df.dropna(subset=["ID"])

    df["DATA"]        = pd.to_datetime(df["DATA"], errors="coerce")
    df["PESO"]        = pd.to_numeric(df["PESO"], errors="coerce").fillna(0)
    df["CAPAC."]      = pd.to_numeric(df["CAPAC."], errors="coerce").fillna(0)
    df["CUSTO FRETE"] = pd.to_numeric(df["CUSTO FRETE"], errors="coerce").fillna(0)
    df["ENTREGAS"]    = pd.to_numeric(df["ENTREGAS"], errors="coerce").fillna(0)
    df["FAIXA"]       = pd.to_numeric(df["FAIXA"], errors="coerce").fillna(0)

    # Preserva PESO original; PESO_AJUSTADO (+10%) é usado nos KPIs
    df["PESO_AJUSTADO"] = df["PESO"] * FATOR_PESO

    df = df.dropna(subset=["DATA"])
    df["MES_KEY"] = df["DATA"].dt.strftime("%Y-%m")
    df["DIA"]     = df["DATA"].dt.strftime("%Y-%m-%d")

    _validar_schema(df, SCHEMA_ESCALA, "ESCALA")
    print(f"   -> {len(df)} registros (PESO_AJUSTADO = PESO × {FATOR_PESO})")
    return df


def load_nf_raw():
    """Lê NF.xlsx bruto — usado como base para load_nf e load_ocorrencias."""
    print("[2/5] Carregando NF...")
    df = _read_excel_cached(NF_PATH)
    _validar_schema(df, SCHEMA_NF, "NF")
    print(f"   -> {len(df)} registros brutos")
    return df


def _empresa_nf(serie):
    """EMPRESA da NF (int, ex.: 9) no mesmo formato da Ocorrência ('09')."""
    return serie.astype(str).str.strip().str.replace(r"\.0$", "", regex=True).str.zfill(2)


def _filtrar_nf(df_raw, codigos, empresa=None):
    """Recorta a NF por UF + lista de transportadoras (e empresa, se informada)
    e monta as chaves de data."""
    df = df_raw[df_raw["UF"] == UF_FILTRO].copy()
    if empresa is not None:
        df = df[_empresa_nf(df["EMPRESA"]) == empresa].copy()
    df["TRANSPORTADORA"] = pd.to_numeric(df["TRANSPORTADORA"], errors="coerce")
    df = df[df["TRANSPORTADORA"].isin(codigos)].copy()

    df["DATA  SAÍDA"]  = pd.to_datetime(df["DATA  SAÍDA"], errors="coerce")
    df["COD. CLIENTE"] = df["COD. CLIENTE"].astype(str)
    df["CHAVE_ENTREGA"] = df["DATA  SAÍDA"].dt.strftime("%Y-%m-%d") + "_" + df["COD. CLIENTE"]
    df["MES_KEY"] = df["DATA  SAÍDA"].dt.strftime("%Y-%m")
    df["DIA"]     = df["DATA  SAÍDA"].dt.strftime("%Y-%m-%d")
    return df


def load_nf(df_raw):
    """Filtra NF por UF, transportadoras e empresa (operação Tirolez roteirizada)."""
    df = _filtrar_nf(df_raw, TRANSPORTADORAS_FILTRO, EMPRESA_REENTREGA)
    print(f"   -> {len(df)} registros (SP + transportadoras + empresa {EMPRESA_REENTREGA})")
    return df


def load_nf_entregas_levitare(df_raw):
    """Notas da empresa Levitare nas transportadoras monitoradas — denominador
    de entregas por transportadora das reentregas do Levitare."""
    df = _filtrar_nf(df_raw, TRANSPORTADORAS_REENTREGA, EMPRESA_REENTREGA_LEVITARE)
    df["NOME TRANSPORTADORA"] = df["NOME TRANSPORTADORA"].replace(TRANSP_RENOMEAR)
    print(f"   -> {len(df)} registros LEVITARE (SP + transportadoras + empresa {EMPRESA_REENTREGA_LEVITARE})")
    return df


def load_nf_levitare(df_raw):
    """Filtra NF pela transportadora do Levitare (CD OSASCO).

    A planilha própria do Levitare registra paradas, sem CEP nem município;
    é por esta recorte da NF que sai a quebra geográfica da operação.
    """
    if not TRANSPORTADORAS_LEVITARE:
        return None
    df = _filtrar_nf(df_raw, TRANSPORTADORAS_LEVITARE)
    print(f"   -> {len(df)} registros LEVITARE (SP + CD OSASCO)")
    return df


def _lookup_transportadoras(nf_raw):
    """Base auxiliar código -> nome de transportadora, sem duplicata, tirada da NF."""
    lk = nf_raw[["TRANSPORTADORA", "NOME TRANSPORTADORA"]].copy()
    lk["TRANSPORTADORA"] = pd.to_numeric(lk["TRANSPORTADORA"], errors="coerce")
    return lk.dropna().drop_duplicates(subset=["TRANSPORTADORA"])


def _cod_inteiro(serie):
    """Código numérico como inteiro anulável; valor não inteiro (ex.: 3.188) vira nulo."""
    v = pd.to_numeric(serie, errors="coerce")
    return v.where(v == v.round()).astype("Int64")


# Uma nota reentregue sai de novo na NF, às vezes por outra transportadora.
# A ocorrência fica com a saída do mesmo dia; sem ela, com a saída mais recente
# até este limite de dias antes da DATA INCLUSÃO (lançamento atrasado).
DIAS_SAIDA_ANTES_OCORRENCIA = 7


def _lookup_transp_por_nota(nf_raw):
    """Saídas da NF por EMPRESA + NFF + COD. CLIENTE + DATA SAÍDA (chave NF x Ocorrência).
    NFF sozinho não é chave: o número se repete entre empresas; a data separa
    as várias saídas da mesma nota."""
    lk = pd.DataFrame({
        "_EMP_NF":    _empresa_nf(nf_raw["EMPRESA"]),
        "_NFF":       _cod_inteiro(nf_raw["NFF"]),
        "_CLI_NF":    _cod_inteiro(nf_raw["COD. CLIENTE"]),
        "_SAIDA_NF":  pd.to_datetime(nf_raw["DATA  SAÍDA"], errors="coerce").dt.normalize(),
        "_TRANSP_NF": pd.to_numeric(nf_raw["TRANSPORTADORA"], errors="coerce"),
        "_PLACA_NF":  _norm_placa(nf_raw["PLACA"]),
    })
    lk = lk.dropna(subset=["_EMP_NF", "_NFF", "_CLI_NF", "_SAIDA_NF", "_TRANSP_NF"])
    return lk.drop_duplicates(subset=["_EMP_NF", "_NFF", "_CLI_NF", "_SAIDA_NF"])


SEM_PLACA = "(sem placa)"


def _norm_placa(serie):
    """Placa sem hífen nem espaço, em maiúscula ('DIG-2176' -> 'DIG2176'); vazia -> SEM_PLACA."""
    p = serie.fillna("").astype(str).str.upper().str.replace(r"[^A-Z0-9]", "", regex=True)
    return p.where(p != "", SEM_PLACA)


def _transp_da_saida(df, transp_nota):
    """Transportadora e placa de cada ocorrência: as da saída da nota no dia da DATA INCLUSÃO
    ou, sem ela, a da saída mais recente até DIAS_SAIDA_ANTES_OCORRENCIA dias antes.
    Mesmo dia com duas transportadoras: fica a primeira linha da NF."""
    oc = pd.DataFrame({
        "_ID":     np.arange(len(df)),
        "_EMP_NF": df["EMPRESA"].to_numpy(),
        "_NFF":    _cod_inteiro(pd.to_numeric(df["DOCUMENTO"], errors="coerce")).to_numpy(),
        "_CLI_NF": _cod_inteiro(df["COD. CLIENTE"]).to_numpy(),
        "_INCL":   pd.to_datetime(df["DATA INCLUSÃO"], errors="coerce").dt.normalize().to_numpy(),
    })
    cand = oc.merge(transp_nota, on=["_EMP_NF", "_NFF", "_CLI_NF"], how="inner")
    cand["_DIAS"] = (cand["_INCL"] - cand["_SAIDA_NF"]).dt.days
    cand = cand[cand["_DIAS"].between(0, DIAS_SAIDA_ANTES_OCORRENCIA)]
    escolha = cand.sort_values("_DIAS", kind="stable").drop_duplicates("_ID").set_index("_ID")
    escolha = escolha[["_TRANSP_NF", "_PLACA_NF"]].reindex(oc["_ID"])
    return escolha["_TRANSP_NF"].to_numpy(), escolha["_PLACA_NF"].fillna(SEM_PLACA).to_numpy()


def _ocorrencias_por_empresa(df_ocorr, transp_lookup, transp_nota, empresa, label):
    df = df_ocorr[df_ocorr["EMPRESA"] == empresa].copy()
    df = df[df["UF"] == UF_FILTRO].copy()
    df = df[df["MOTIVO OCORRÊNCIA"] == MOTIVO_REENTREGA].copy()

    # Transportadora = a da NF, casada por EMPRESA + NFF (DOCUMENTO) + COD. CLIENTE
    # + DATA INCLUSÃO x DATA SAÍDA (ver _transp_da_saida)
    df = df.reset_index(drop=True)
    df["DOCUMENTO"] = pd.to_numeric(df["DOCUMENTO"], errors="coerce")
    df["TRANSPORTADORA"], df["PLACA"] = _transp_da_saida(df, transp_nota)

    # Sem saída da nota na NF (ex.: Levitare antes de 27/07): usa o código TRANSP da
    # ocorrência; a placa fica SEM_PLACA
    sem_nf = df["TRANSPORTADORA"].isna()
    if sem_nf.any():
        df.loc[sem_nf, "TRANSPORTADORA"] = pd.to_numeric(df.loc[sem_nf, "TRANSP"], errors="coerce")
        restantes = int(df["TRANSPORTADORA"].isna().sum())
        print(f"   [AVISO] {label}: {int(sem_nf.sum())} ocorrências sem saída da nota na NF "
              f"({int(sem_nf.sum()) - restantes} preenchidas pelo TRANSP, {restantes} sem transportadora)")

    df = df.merge(transp_lookup, on="TRANSPORTADORA", how="left")
    sem_nome = df["NOME TRANSPORTADORA"].isna() & df["TRANSPORTADORA"].notna()
    if sem_nome.any():
        print(f"   [AVISO] {label}: {int(sem_nome.sum())} ocorrências com código de transportadora fora da NF")
        df.loc[sem_nome, "NOME TRANSPORTADORA"] = "COD " + df.loc[sem_nome, "TRANSPORTADORA"].astype(int).astype(str)
    df["NOME TRANSPORTADORA"] = df["NOME TRANSPORTADORA"].fillna("(sem transportadora)")

    # Só contam as transportadoras monitoradas (config.json: transportadoras + transportadoras_levitare)
    antes = len(df)
    df = df[df["TRANSPORTADORA"].isin(TRANSPORTADORAS_REENTREGA)].copy()
    removidas = antes - len(df)
    if removidas > 0:
        print(f"   [FILTRO] {label}: {removidas} ocorrências removidas (transportadoras não monitoradas)")
    df["NOME TRANSPORTADORA"] = df["NOME TRANSPORTADORA"].replace(TRANSP_RENOMEAR)

    df["DATA INCLUSÃO"] = pd.to_datetime(df["DATA INCLUSÃO"], errors="coerce")
    df["COD. CLIENTE"]  = df["COD. CLIENTE"].astype(str)
    df["CHAVE_ENTREGA"] = df["DATA INCLUSÃO"].dt.strftime("%Y-%m-%d") + "_" + df["COD. CLIENTE"]
    df["MES_KEY"] = df["DATA INCLUSÃO"].dt.strftime("%Y-%m")
    df["DIA"]     = df["DATA INCLUSÃO"].dt.strftime("%Y-%m-%d")
    print(f"   -> {label}: {len(df)} registros | {df['CHAVE_ENTREGA'].nunique()} reentregas")
    return df


def load_ocorrencias(nf_raw, nf_filtrado):
    print("[3/5] Carregando Ocorrências...")
    aba = _aba_com_colunas(OCORRENCIAS_PATH, SCHEMA_OCORR)
    print(f"   -> aba: {aba}")
    df = _read_excel_cached(OCORRENCIAS_PATH, sheet_name=aba)
    _validar_schema(df, SCHEMA_OCORR, "OCORRENCIAS")
    df["EMPRESA"] = df["EMPRESA"].astype(str).str.strip().str.zfill(2)
    transp_lookup = _lookup_transportadoras(nf_raw)
    transp_nota   = _lookup_transp_por_nota(nf_raw)
    print(f"   -> base auxiliar: {len(transp_lookup)} transportadoras (código x nome)")
    tirolez  = _ocorrencias_por_empresa(df, transp_lookup, transp_nota, EMPRESA_REENTREGA,          "TIROLEZ")
    levitare = _ocorrencias_por_empresa(df, transp_lookup, transp_nota, EMPRESA_REENTREGA_LEVITARE, "LEVITARE")
    return tirolez, levitare


def _norm_cod_cliente(serie):
    """COD. CLIENTE vem como int na Ocorrência e float (ex.: 123.0) em Clientes.
    Normaliza ambos para inteiro-string ('123') para casar no merge."""
    return _cod_inteiro(serie).astype(str)


def load_clientes_canal():
    """Lê Clientes.xlsx e devolve o lookup COD. CLIENTE -> NOME CANAL."""
    print("[3b/5] Carregando Clientes (canal de vendas)...")
    df = _read_excel_cached(CLIENTES_PATH)
    if "COD. CLIENTE" not in df.columns or "NOME CANAL" not in df.columns:
        print("   [AVISO] Clientes.xlsx sem 'COD. CLIENTE'/'NOME CANAL' — canal ignorado")
        return None
    df["COD. CLIENTE"] = _norm_cod_cliente(df["COD. CLIENTE"])
    lookup = df.drop_duplicates(subset=["COD. CLIENTE"])[["COD. CLIENTE", "NOME CANAL"]]
    print(f"   -> {len(lookup)} clientes com canal")
    return lookup


def add_canal(reentregas, canal_lookup):
    """Adiciona a coluna NOME CANAL às reentregas (merge por COD. CLIENTE)."""
    if canal_lookup is None or "COD. CLIENTE" not in reentregas.columns:
        return reentregas
    df = reentregas.copy()
    df["COD. CLIENTE"] = _norm_cod_cliente(df["COD. CLIENTE"])
    df = df.merge(canal_lookup, on="COD. CLIENTE", how="left")
    df["NOME CANAL"] = df["NOME CANAL"].fillna("(sem cadastro)")
    return df


def load_frota():
    print("[4/5] Carregando Disponibilidade de Frota...")
    disp = _read_excel_cached(FROTA_PATH, sheet_name="DISPONIBILIZADO")
    util = _read_excel_cached(FROTA_PATH, sheet_name="UTILIZADO")

    for d in [disp, util]:
        d["Data"] = pd.to_datetime(d["Data"], errors="coerce")
        d.dropna(subset=["Data"], inplace=True)
        d["MES_KEY"] = d["Data"].dt.strftime("%Y-%m")
        d["DIA"]     = d["Data"].dt.strftime("%Y-%m-%d")
        d["Veiculo"] = d["Veiculo"].astype(str).str.strip().str.upper()

    print(f"   -> Disponibilizado: {len(disp)} | Utilizado: {len(util)}")
    return disp, util


def _norm_col(nome):
    """Nome de coluna sem acento, caixa ou pontuação ("Carro Nº" -> "CARRONO")."""
    txt = unicodedata.normalize("NFKD", str(nome)).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Z0-9]", "", txt.upper())


def _datas_excel(serie):
    """Datas de uma coluna que mistura data de verdade com número serial do Excel."""
    num = pd.to_numeric(serie, errors="coerce")
    serial = num.notna() & ~serie.map(lambda v: isinstance(v, (datetime, pd.Timestamp)))
    datas = pd.to_datetime(serie.where(~serial), errors="coerce")
    datas[serial] = pd.to_datetime(num[serial], unit="D", origin="1899-12-30")
    return datas


def _load_pedidos(path, nome):
    """Lê uma planilha de pedidos por carro (Dedicados.xlsx / Planejado.xlsx): uma linha por pedido.

    O número do carro (Carro N) se repete entre pedidos e recomeça a cada dia,
    então veículo = DIA + carro e entrega = DIA + carro + Razão Social.
    Devolve DIA, MES_KEY, PESO, RAZAO, CIDADE, UF, CHAVE_VEICULO e CHAVE_ENTREGA.
    """
    print(f"[+] Carregando {nome}...")
    vazio = pd.DataFrame(columns=["DIA", "MES_KEY", "PESO", "RAZAO", "CIDADE", "UF",
                                  "CHAVE_VEICULO", "CHAVE_ENTREGA"])
    if not os.path.exists(path):
        print(f"   [AVISO] {path} não encontrado — {nome} fica sem dados")
        return vazio

    df = pd.read_excel(path)
    if df.empty:
        # Planilha zerada (sem linhas, ou até sem cabeçalho): nada a somar
        print(f"   -> planilha vazia — {nome} fica sem dados")
        return vazio
    norm = {_norm_col(c): c for c in df.columns}
    def col(*prefixos):
        for p in prefixos:
            if p in norm:
                return norm[p]
        for p in prefixos:
            for n, c in norm.items():
                if n.startswith(p):
                    return c
        return None
    c_data, c_carro, c_razao, c_peso = col("DATASAIDA"), col("CARRON"), col("RAZAOSOCIAL"), col("PESO")
    faltando = [n for n, c in [("Data Saida", c_data), ("Carro N", c_carro),
                               ("Razão Social", c_razao), ("Peso", c_peso)] if c is None]
    if faltando:
        raise ValueError(
            f"[SCHEMA] {nome}: colunas faltando → {faltando}\n"
            f"         Colunas presentes: {df.columns.tolist()}")

    df = df.dropna(subset=[c_data, c_carro])
    data = _datas_excel(df[c_data])
    df = df[data.notna()]
    data = data[data.notna()]
    carro = pd.to_numeric(df[c_carro], errors="coerce")
    # 3 e "3.0" são o mesmo carro; texto não numérico fica como veio
    carro = carro.map(lambda v: f"{v:g}" if pd.notna(v) else None).fillna(
        df[c_carro].astype(str).str.strip().str.upper())
    def texto(c):
        if c is None:
            return ""
        return df[c].fillna("").astype(str).str.strip().str.upper()

    out = pd.DataFrame({
        "DIA":     data.dt.strftime("%Y-%m-%d"),
        "MES_KEY": data.dt.strftime("%Y-%m"),
        "PESO":    pd.to_numeric(df[c_peso], errors="coerce").fillna(0),
        "RAZAO":   texto(c_razao),
        "CIDADE":  texto(col("CIDADE")),
        "UF":      texto(col("UF")),
    })
    out["CHAVE_VEICULO"] = out["DIA"] + "|" + carro
    out["CHAVE_ENTREGA"] = out["CHAVE_VEICULO"] + "|" + out["RAZAO"]
    print(f"   -> {len(out)} pedidos | {out['CHAVE_VEICULO'].nunique()} veículos | "
          f"{out['CHAVE_ENTREGA'].nunique()} entregas | {out['DIA'].nunique()} dias")
    return out


def load_dedicados():
    """Cargas dedicadas da Tirolez (somam nos cartões do Roteiro)."""
    return _load_pedidos(DEDICADOS_PATH, "DEDICADOS")


def build_planejado():
    """Planejado.xlsx consolidado por entrega (DIA + carro + Razão Social)."""
    ped = _load_pedidos(PLANEJADO_PATH, "PLANEJADO")
    g = ped.groupby("CHAVE_ENTREGA").agg(
        DIA=("DIA", "first"), razao=("RAZAO", "first"), cidade=("CIDADE", "first"),
        uf=("UF", "first"), peso=("PESO", "sum")).reset_index(drop=True)
    g["peso"] = g["peso"].round(2)
    return json.loads(g.sort_values(["DIA", "razao"]).to_json(orient="records"))


def _num_br(serie):
    """Número que pode vir como texto pt-BR ("3.591,42") ou já numérico."""
    def conv(v):
        if isinstance(v, str):
            v = v.strip().replace(".", "").replace(",", ".")
        return pd.to_numeric(v, errors="coerce")
    return serie.map(conv).fillna(0)


def build_pendente():
    """Pendente.xlsx: uma linha por entrega pendente (a linha de total do rodapé é descartada)."""
    print("[+] Carregando PENDENTE...")
    if not os.path.exists(PENDENTE_PATH):
        print(f"   [AVISO] {PENDENTE_PATH} não encontrado — sem entregas pendentes")
        return []
    df = pd.read_excel(PENDENTE_PATH, dtype=object)
    if df.empty:
        # Planilha zerada (sem linhas, ou até sem cabeçalho) = nada pendente
        print("   -> planilha vazia — sem entregas pendentes")
        return []
    norm = {_norm_col(c): c for c in df.columns}
    cols = {"cliente": "CLIENTE", "cidade": "MUNICIPIO", "uf": "ESTADO", "peso": "ENTREGAPESO"}
    faltando = [n for n in cols.values() if n not in norm]
    if faltando:
        raise ValueError(
            f"[SCHEMA] PENDENTE: colunas faltando → {faltando}\n"
            f"         Colunas presentes: {df.columns.tolist()}")
    out = pd.DataFrame({k: df[norm[n]] for k, n in cols.items()})
    for k in ("cliente", "cidade", "uf"):
        out[k] = out[k].fillna("").astype(str).str.strip().str.upper()
    out["peso"] = _num_br(out["peso"]).round(2)
    # O rodapé de total traz só a contagem em Cliente e as somas — sem município nem UF
    out = out[(out["cliente"] != "") & ((out["cidade"] != "") | (out["uf"] != ""))]
    print(f"   -> {len(out)} entregas pendentes | {out['peso'].sum():,.2f} kg")
    return json.loads(out.to_json(orient="records"))


def build_dedicados(ded):
    """Totais das cargas dedicadas (geral, por dia e por mês) para os cartões do Roteiro."""
    agg = {"peso": ("PESO", "sum"), "veiculos": ("CHAVE_VEICULO", "nunique"),
           "entregas": ("CHAVE_ENTREGA", "nunique")}
    def grain(by):
        g = ded.groupby(by).agg(**agg).reset_index().sort_values(by)
        g["peso"] = g["peso"].round(2)
        return json.loads(g.to_json(orient="records"))
    return {
        "kpis": {
            "peso_total":   round(float(ded["PESO"].sum()), 2),
            "qtd_veiculos": int(ded["CHAVE_VEICULO"].nunique()),
            "qtd_entregas": int(ded["CHAVE_ENTREGA"].nunique()),
        },
        "por_dia": grain("DIA"),
        "por_mes": grain("MES_KEY"),
    }


def load_levitare():
    print("[5/6] Carregando LEVITARE...")
    df = _read_excel_cached(LEVITARE_PATH, sheet_name="Base", header=0)
    df = df.rename(columns={
        "Data":                  "DATA",
        "Número de paradas":     "ENTREGAS",
        "Tipos de Equipamento":  "VEICULO",
        "Entrega Total PESO":    "PESO",
        "Capacidade":            "CAPAC.",
        "Frete":                 "CUSTO FRETE",
    })
    df["DATA"]        = pd.to_datetime(df["DATA"], errors="coerce")
    df["PESO"]        = pd.to_numeric(df["PESO"], errors="coerce").fillna(0)
    df["CAPAC."]      = pd.to_numeric(df["CAPAC."], errors="coerce").fillna(0)
    df["CUSTO FRETE"] = pd.to_numeric(df["CUSTO FRETE"], errors="coerce").fillna(0)
    df["ENTREGAS"]    = pd.to_numeric(df["ENTREGAS"], errors="coerce").fillna(0)
    df = df.dropna(subset=["DATA"])
    df["PESO_AJUSTADO"] = df["PESO"]   # sem fator de ajuste no Levitare
    df["MES_KEY"] = df["DATA"].dt.strftime("%Y-%m")
    df["DIA"]     = df["DATA"].dt.strftime("%Y-%m-%d")
    print(f"   -> {len(df)} registros | {df['DIA'].nunique()} dias")
    return df


def _faixa_peso_label(p):
    """Classifica um peso (kg) em uma das faixas configuradas."""
    for limite, label in zip(FAIXAS_PESO_LIMITES, FAIXAS_PESO_LABELS):
        if p <= limite:
            return label
    return FAIXAS_PESO_LABELS[-1]


def _reent_faixa_peso_dia(reentregas, justificativa):
    """Reentregas de uma justificativa, por faixa de peso e por DIA.

    Nível de REENTREGA (CHAVE_ENTREGA = data+cliente): soma o PESO LIQUIDO de
    todos os documentos da mesma reentrega e a classifica numa única faixa pelo
    peso total. Assim a contagem (qtd) bate com 'reentregas_justificativa'
    (distinct CHAVE_ENTREGA) em vez de contar documentos/linhas. Granular por
    DIA para o filtro de mês.
    """
    fh = reentregas[reentregas["DESC JUST OC"] == justificativa].copy()
    fh["PESO LIQUIDO"] = pd.to_numeric(fh["PESO LIQUIDO"], errors="coerce").fillna(0)

    # Consolida documentos da mesma reentrega antes de classificar a faixa
    por_reent = (fh.groupby(["DIA", "CHAVE_ENTREGA"])
                   .agg(peso=("PESO LIQUIDO", "sum"))
                   .reset_index())
    por_reent["FAIXA_PESO"] = por_reent["peso"].apply(_faixa_peso_label)

    return (por_reent.groupby(["DIA", "FAIXA_PESO"])
              .agg(qtd=("CHAVE_ENTREGA", "nunique"), peso=("peso", "sum"))
              .reset_index()
              .sort_values(["DIA", "FAIXA_PESO"]))


# ============================================================
# DISTRIBUIÇÃO GEOGRÁFICA DAS ENTREGAS (base NF)
# ============================================================
# Zonas da capital pelo prefixo do CEP (2 primeiros dígitos).
ZONAS_SP_CEP = {
    "01": "Centro",
    "02": "Norte",
    "03": "Leste I",
    "04": "Sul",
    "05": "Oeste",
    "08": "Leste II (extremo)",
}

# Os 39 municípios da Região Metropolitana de São Paulo (sem a capital).
RMSP = {
    "ARUJA", "BARUERI", "BIRITIBA MIRIM", "CAIEIRAS", "CAJAMAR", "CARAPICUIBA",
    "COTIA", "DIADEMA", "EMBU DAS ARTES", "EMBU-GUACU", "FERRAZ DE VASCONCELOS",
    "FRANCISCO MORATO", "FRANCO DA ROCHA", "GUARAREMA", "GUARULHOS",
    "ITAPECERICA DA SERRA", "ITAPEVI", "ITAQUAQUECETUBA", "JANDIRA", "JUQUITIBA",
    "MAIRIPORA", "MAUA", "MOGI DAS CRUZES", "OSASCO", "PIRAPORA DO BOM JESUS",
    "POA", "RIBEIRAO PIRES", "RIO GRANDE DA SERRA", "SALESOPOLIS", "SANTA ISABEL",
    "SANTANA DE PARNAIBA", "SANTO ANDRE", "SAO BERNARDO DO CAMPO",
    "SAO CAETANO DO SUL", "SAO LOURENCO DA SERRA", "SUZANO", "TABOAO DA SERRA",
    "VARGEM GRANDE PAULISTA",
}

# Municípios do litoral, com a sub-região a que pertencem.
LITORAL = {
    "SANTOS": "Baixada Santista", "SAO VICENTE": "Baixada Santista",
    "GUARUJA": "Baixada Santista", "PRAIA GRANDE": "Baixada Santista",
    "CUBATAO": "Baixada Santista", "MONGAGUA": "Baixada Santista",
    "ITANHAEM": "Baixada Santista", "PERUIBE": "Baixada Santista",
    "BERTIOGA": "Baixada Santista",
    "CARAGUATATUBA": "Litoral Norte", "SAO SEBASTIAO": "Litoral Norte",
    "ILHABELA": "Litoral Norte", "UBATUBA": "Litoral Norte",
    "IGUAPE": "Litoral Sul", "CANANEIA": "Litoral Sul",
    "ILHA COMPRIDA": "Litoral Sul",
}

CAPITAL = {"SAO PAULO", "SÃO PAULO"}

# A NF grava os municípios sem acento e em caixa alta. Este mapa devolve o nome
# como ele deve aparecer no slide; o que não estiver aqui cai no fallback
# _titulo_municipio (Title Case com preposições em minúscula).
MUNICIPIOS_DISPLAY = {
    "ARUJA": "Arujá", "CARAPICUIBA": "Carapicuíba", "EMBU-GUACU": "Embu-Guaçu",
    "GUARAREMA": "Guararema", "ITAPECERICA DA SERRA": "Itapecerica da Serra",
    "JUQUITIBA": "Juquitiba", "MAIRIPORA": "Mairiporã", "MAUA": "Mauá",
    "PIRAPORA DO BOM JESUS": "Pirapora do Bom Jesus", "POA": "Poá",
    "RIBEIRAO PIRES": "Ribeirão Pires", "SALESOPOLIS": "Salesópolis",
    "SANTA ISABEL": "Santa Isabel", "SANTANA DE PARNAIBA": "Santana de Parnaíba",
    "SANTO ANDRE": "Santo André", "SAO BERNARDO DO CAMPO": "São Bernardo do Campo",
    "SAO CAETANO DO SUL": "São Caetano do Sul",
    "SAO LOURENCO DA SERRA": "São Lourenço da Serra",
    "TABOAO DA SERRA": "Taboão da Serra",
    "GUARUJA": "Guarujá", "CUBATAO": "Cubatão", "MONGAGUA": "Mongaguá",
    "ITANHAEM": "Itanhaém", "PERUIBE": "Peruíbe", "SAO VICENTE": "São Vicente",
    "SAO SEBASTIAO": "São Sebastião", "CANANEIA": "Cananéia",
    "CARAGUATATUBA": "Caraguatatuba",
}

_PREPOSICOES = {"da", "das", "de", "do", "dos", "e"}


def _titulo_municipio(nome):
    """Title Case mantendo preposições em minúscula (Sao Bernardo do Campo)."""
    if nome in MUNICIPIOS_DISPLAY:
        return MUNICIPIOS_DISPLAY[nome]
    partes = [p.capitalize() for p in nome.lower().split()]
    return " ".join(p if i == 0 or p not in _PREPOSICOES else p
                    for i, p in enumerate(partes)).replace(" Da ", " da ")              .replace(" Das ", " das ").replace(" De ", " de ")              .replace(" Do ", " do ").replace(" Dos ", " dos ")


def _classificar_local(cidade, cep):
    """Devolve (bloco, area) para uma entrega da NF.

    Capital -> zona pelo prefixo do CEP; RMSP e Litoral -> nome do município;
    o resto cai em Interior.
    """
    if cidade in CAPITAL:
        pfx = cep[:2] if len(cep) >= 2 else ""
        return "Capital", ZONAS_SP_CEP.get(pfx, "Sem CEP")
    if cidade in LITORAL:
        return "Litoral", _titulo_municipio(cidade)
    if cidade in RMSP:
        return "RMSP", _titulo_municipio(cidade)
    return "Interior", _titulo_municipio(cidade)


def build_regioes(nf, nf_levi=None):
    """Entregas por operação, bloco geográfico e área, granular por DIA.

    A capital é quebrada em zonas pelo prefixo do CEP; RMSP e Litoral, por
    município. Entregas = CHAVE_ENTREGA distinta, mesma métrica dos demais KPIs.
    A coluna OP ('tirolez' / 'levitare') alimenta o seletor de operação do slide.
    """
    partes = []
    tir = nf.copy()
    tir["OP"] = "tirolez"
    partes.append(tir)
    if nf_levi is not None and len(nf_levi):
        levi = nf_levi.copy()
        levi["OP"] = "levitare"
        partes.append(levi)
    df = pd.concat(partes, ignore_index=True)
    df["CIDADE_N"] = df["CIDADE"].astype(str).str.strip().str.upper()
    df["CEP_N"]    = (df["COD. CEP"].astype(str)
                        .str.replace(r"\D", "", regex=True).str.zfill(8))
    df["PESO BRUTO"] = pd.to_numeric(df["PESO BRUTO"], errors="coerce").fillna(0)

    classes = df.apply(lambda r: _classificar_local(r["CIDADE_N"], r["CEP_N"]), axis=1)
    df["BLOCO"] = [c[0] for c in classes]
    df["AREA"]  = [c[1] for c in classes]

    g = (df.groupby(["OP", "DIA", "BLOCO", "AREA"])
           .agg(entregas=("CHAVE_ENTREGA", "nunique"),
                notas=("NFF", "nunique"),
                peso=("PESO BRUTO", "sum"))
           .reset_index()
           .sort_values(["OP", "DIA", "BLOCO", "AREA"]))
    g["peso"] = g["peso"].round(2)

    for op, sub in df.groupby("OP"):
        print(f"   -> geografia {op}: {sub['CHAVE_ENTREGA'].nunique()} entregas "
              f"em {sub['AREA'].nunique()} áreas")
    return g


def _nf_canal_dia(nf):
    """Entregas (CHAVE_ENTREGA distinta) por dia e canal de vendas."""
    if "NOME CANAL" not in nf.columns:
        return pd.DataFrame(columns=["DIA", "NOME CANAL", "entregas"])
    return nf.groupby(["DIA", "NOME CANAL"]).agg(entregas=("CHAVE_ENTREGA", "nunique")).reset_index()


# ============================================================
# KPIs PRINCIPAIS
# ============================================================
def build_kpis(escala, nf, nf_raw, reentregas, frota_disp, frota_util, nf_levi=None):
    print("\n[ETL] Calculando KPIs...")

    kpis = _escala_kpis(escala)

    total_reentregas  = int(reentregas["CHAVE_ENTREGA"].nunique())
    qtd_entregas_nf   = int(nf["CHAVE_ENTREGA"].nunique())
    if nf_levi is not None:
        qtd_entregas_nf += int(nf_levi["CHAVE_ENTREGA"].nunique())
    pct_reentregas    = (total_reentregas / qtd_entregas_nf * 100) if qtd_entregas_nf > 0 else 0

    kpis["reentregas"]      = total_reentregas
    kpis["qtd_entregas_nf"] = qtd_entregas_nf
    kpis["pct_reentregas"]  = round(pct_reentregas, 2)

    # === ESCALA: por dia / mês / veículo ===
    dia_group  = kpi_grain(escala, "DIA").sort_values("DIA")
    mes_group  = kpi_grain(escala, "MES_KEY").sort_values("MES_KEY")
    veic_group = kpi_grain(escala, "VEICULO")
    veic_dia   = kpi_grain(escala, ["DIA",     "VEICULO"])
    veic_mes   = kpi_grain(escala, ["MES_KEY", "VEICULO"])

    # === FAIXAS DE KM ===
    def _faixa_grains(df_sub):
        return (
            kpi_grain(df_sub, "VEICULO"),
            kpi_grain(df_sub, ["DIA",     "VEICULO"]),
            kpi_grain(df_sub, ["MES_KEY", "VEICULO"]),
        )

    dist_0_100_veic, dist_0_100_dia, dist_0_100_mes = _faixa_grains(escala[escala["FAIXA"].isin([1, 2])])
    dist_100p_veic,  dist_100p_dia,  dist_100p_mes  = _faixa_grains(escala[escala["FAIXA"] >= 3])

    # === REENTREGAS ===
    nf_transp = nf.groupby("NOME TRANSPORTADORA").agg(
        entregas=("CHAVE_ENTREGA", "nunique"),
    ).reset_index()

    if nf_levi is not None:
        # Entregas por transportadora do Levitare vêm da NF da empresa Levitare
        # e se somam às da Tirolez (mesma transportadora atende as duas).
        levi_transp = nf_levi.groupby("NOME TRANSPORTADORA").agg(
            entregas=("CHAVE_ENTREGA", "nunique"),
        ).reset_index()
        nf_transp = pd.concat([nf_transp, levi_transp]).groupby(
            "NOME TRANSPORTADORA", as_index=False)["entregas"].sum()

    reent_transp = reentregas.groupby("NOME TRANSPORTADORA").agg(
        reentregas=("CHAVE_ENTREGA", "nunique"),
    ).reset_index().sort_values("reentregas", ascending=False)
    reent_transp = reent_transp.merge(nf_transp, on="NOME TRANSPORTADORA", how="left").fillna(0)
    reent_transp["entregas"] = reent_transp["entregas"].astype(int)
    reent_transp["pct"] = np.where(
        reent_transp["entregas"] > 0,
        round(reent_transp["reentregas"] / reent_transp["entregas"] * 100, 2),
        0,
    )

    reent_just = reentregas.groupby("DESC JUST OC").agg(
        reentregas=("CHAVE_ENTREGA", "nunique"),
    ).reset_index().sort_values("reentregas", ascending=False)
    tj = reent_just["reentregas"].sum()
    reent_just["pct"] = round(reent_just["reentregas"] / tj * 100, 2) if tj > 0 else 0

    reent_transp_just = reentregas.groupby(["NOME TRANSPORTADORA", "DESC JUST OC"]).agg(
        reentregas=("CHAVE_ENTREGA", "nunique"),
    ).reset_index().sort_values("reentregas", ascending=False)

    # Granular por DIA
    reent_transp_dia_g    = reentregas.groupby(["DIA", "NOME TRANSPORTADORA"]).agg(reentregas=("CHAVE_ENTREGA", "nunique")).reset_index()
    nf_transp_dia_g       = nf.groupby(["DIA", "NOME TRANSPORTADORA"]).agg(entregas=("CHAVE_ENTREGA", "nunique")).reset_index()

    if nf_levi is not None:
        levi_transp_dia = nf_levi.groupby(["DIA", "NOME TRANSPORTADORA"]).agg(entregas=("CHAVE_ENTREGA", "nunique")).reset_index()
        nf_transp_dia_g = pd.concat([nf_transp_dia_g, levi_transp_dia]).groupby(
            ["DIA", "NOME TRANSPORTADORA"], as_index=False)["entregas"].sum()
    reent_just_dia_g      = reentregas.groupby(["DIA", "DESC JUST OC"]).agg(reentregas=("CHAVE_ENTREGA", "nunique")).reset_index()
    reent_transp_just_dia_g = reentregas.groupby(["DIA", "NOME TRANSPORTADORA", "DESC JUST OC"]).agg(reentregas=("CHAVE_ENTREGA", "nunique")).reset_index()

    reent_dia = reentregas.groupby("DIA").agg(reentregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("DIA")
    reent_mes = reentregas.groupby("MES_KEY").agg(reentregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("MES_KEY")
    nf_dia    = nf.groupby("DIA").agg(qtd_entregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("DIA")
    nf_mes    = nf.groupby("MES_KEY").agg(qtd_entregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("MES_KEY")

    if nf_levi is not None:
        levi_nf_dia = nf_levi.groupby("DIA").agg(qtd_entregas=("CHAVE_ENTREGA", "nunique")).reset_index()
        levi_nf_mes = nf_levi.groupby("MES_KEY").agg(qtd_entregas=("CHAVE_ENTREGA", "nunique")).reset_index()
        nf_dia = pd.concat([nf_dia, levi_nf_dia]).groupby("DIA", as_index=False)["qtd_entregas"].sum().sort_values("DIA")
        nf_mes = pd.concat([nf_mes, levi_nf_mes]).groupby("MES_KEY", as_index=False)["qtd_entregas"].sum().sort_values("MES_KEY")

    # === FORA DE HORÁRIO: peso das reentregas por faixa (granular por DIA) ===
    # Analisa o peso líquido das reentregas cuja justificativa é "FORA DE HORARIO",
    # distribuído em três faixas de peso. Nível de linha/ocorrência (cada documento
    # tem seu PESO LIQUIDO), granular por DIA para o filtro de mês do dashboard.
    reent_fh_peso_dia = _reent_faixa_peso_dia(reentregas, JUST_FORA_HORARIO)

    # === REENTREGAS POR CANAL DE VENDAS (granular por DIA) ===
    # reentregas = CHAVE_ENTREGA distinta (data+cliente); peso = soma do PESO LIQUIDO
    # de todos os documentos da reentrega. Peso médio é recalculado no dashboard
    # após o filtro de mês (peso_total / reentregas), para não distorcer médias.
    if "NOME CANAL" in reentregas.columns:
        _rc = reentregas.copy()
        _rc["peso"] = pd.to_numeric(_rc.get("PESO LIQUIDO", 0), errors="coerce").fillna(0)
        reent_canal_dia = _rc.groupby(["DIA", "NOME CANAL"]).agg(
            reentregas=("CHAVE_ENTREGA", "nunique"),
            peso=("peso", "sum"),
        ).reset_index()
    else:
        reent_canal_dia = pd.DataFrame(columns=["DIA", "NOME CANAL", "reentregas", "peso"])

    # Reentregas FORA DE HORARIO por canal e dia (reentregas distintas + peso)
    if "NOME CANAL" in reentregas.columns:
        _fh = reentregas[reentregas["DESC JUST OC"] == JUST_FORA_HORARIO].copy()
        _fh["peso"] = pd.to_numeric(_fh.get("PESO LIQUIDO", 0), errors="coerce").fillna(0)
        reent_canal_fh_dia = _fh.groupby(["DIA", "NOME CANAL"]).agg(
            reentregas=("CHAVE_ENTREGA", "nunique"),
            peso=("peso", "sum"),
        ).reset_index()
    else:
        reent_canal_fh_dia = pd.DataFrame(columns=["DIA", "NOME CANAL", "reentregas", "peso"])

    # Entregas (NF) por canal e dia — base para o % de reentrega por canal
    nf_canal_dia = _nf_canal_dia(nf)
    if nf_levi is not None:
        nf_canal_dia = pd.concat([nf_canal_dia, _nf_canal_dia(nf_levi)]).groupby(
            ["DIA", "NOME CANAL"], as_index=False)["entregas"].sum()

    # === FROTA ===
    total_disp    = len(frota_disp)
    total_util    = len(frota_util)
    pct_util_geral = round(total_util / total_disp * 100, 2) if total_disp > 0 else 0

    def _frota_merge(d_grp, u_grp, by):
        d = d_grp.groupby(by).size().reset_index(name="disponibilizado")
        u = u_grp.groupby(by).size().reset_index(name="utilizado")
        m = d.merge(u, on=by, how="left").fillna(0)
        m["utilizado"] = m["utilizado"].astype(int)
        m["pct"] = round(m["utilizado"] / m["disponibilizado"] * 100, 2)
        return m

    frota_transp    = _frota_merge(frota_disp, frota_util, "Transportadora").sort_values("disponibilizado", ascending=False)
    frota_veic      = _frota_merge(frota_disp, frota_util, "Veiculo").sort_values("disponibilizado", ascending=False)
    frota_dia       = _frota_merge(frota_disp, frota_util, "DIA").sort_values("DIA")
    frota_mes       = _frota_merge(frota_disp, frota_util, "MES_KEY").sort_values("MES_KEY")
    frota_transp_dia = _frota_merge(frota_disp, frota_util, ["DIA", "Transportadora"])
    frota_veic_dia   = _frota_merge(frota_disp, frota_util, ["DIA", "Veiculo"])

    meses_disponiveis = sorted(escala["MES_KEY"].unique().tolist())
    dias_disponiveis  = sorted(escala["DIA"].unique().tolist())
    meses_reent = sorted(reentregas["MES_KEY"].dropna().unique().tolist())
    dias_reent  = sorted(reentregas["DIA"].dropna().unique().tolist())
    meses_frota = sorted(frota_disp["MES_KEY"].dropna().unique().tolist())
    dias_frota  = sorted(frota_disp["DIA"].dropna().unique().tolist())

    def r(df):
        return json.loads(df.to_json(orient="records", date_format="iso"))

    return {
        "gerado_em": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "kpis":     kpis,
        "filtros":  {
            "meses": meses_disponiveis, "dias": dias_disponiveis,
            "meses_reent": meses_reent, "dias_reent": dias_reent,
            "meses_frota": meses_frota, "dias_frota": dias_frota,
        },
        "por_dia":          r(dia_group),
        "por_mes":          r(mes_group),
        "por_veiculo":      r(veic_group),
        "por_veiculo_dia":  r(veic_dia),
        "por_veiculo_mes":  r(veic_mes),
        "dist_0_100_veic":  r(dist_0_100_veic),
        "dist_0_100_dia":   r(dist_0_100_dia),
        "dist_0_100_mes":   r(dist_0_100_mes),
        "dist_100p_veic":   r(dist_100p_veic),
        "dist_100p_dia":    r(dist_100p_dia),
        "dist_100p_mes":    r(dist_100p_mes),
        "reentregas_transportadora":  r(reent_transp),
        "reentregas_justificativa":   r(reent_just),
        "reentregas_transp_just":     r(reent_transp_just),
        "reentregas_transp_dia":      r(reent_transp_dia_g),
        "nf_transp_dia":              r(nf_transp_dia_g),
        "reentregas_just_dia":        r(reent_just_dia_g),
        "reentregas_transp_just_dia": r(reent_transp_just_dia_g),
        "reentregas_dia":             r(reent_dia),
        "reentregas_mes":             r(reent_mes),
        "regioes_dia":               r(build_regioes(nf, load_nf_levitare(nf_raw))),
        "nf_entregas_dia":            r(nf_dia),
        "nf_entregas_mes":            r(nf_mes),
        "reent_fh_peso_dia":          r(reent_fh_peso_dia),
        "reentregas_canal_dia":       r(reent_canal_dia),
        "reent_canal_fh_dia":         r(reent_canal_fh_dia),
        "nf_canal_dia":               r(nf_canal_dia),
        "frota_kpis":          {"total_disp": total_disp, "total_util": total_util, "pct_util": pct_util_geral},
        "frota_transportadora": r(frota_transp),
        "frota_veiculo":        r(frota_veic),
        "frota_dia":            r(frota_dia),
        "frota_mes":            r(frota_mes),
        "frota_transp_dia":     r(frota_transp_dia),
        "frota_veic_dia":       r(frota_veic_dia),
    }


# ============================================================
# MAIN
# ============================================================
def _validar_caminhos():
    erros = []
    if not os.path.isdir(DADOS_DIR):
        erros.append(f"Pasta 'Dados/' não encontrada: {DADOS_DIR}\n"
                     "  → Crie a pasta e coloque NF.xlsx e Ocorrencias.xlsx nela.")
    else:
        for path, nome in [(NF_PATH, "NF.xlsx"), (OCORRENCIAS_PATH, "Ocorrencias.xlsx"),
                           (CLIENTES_PATH, "Clientes.xlsx")]:
            if not os.path.exists(path):
                erros.append(f"Arquivo não encontrado: {path}")
    for path, nome in [
        (ESCALA_PATH,   "ESCALA   (config.json → caminhos.escala)"),
        (FROTA_PATH,    "FROTA    (config.json → caminhos.frota)"),
        (LEVITARE_PATH, "LEVITARE (config.json → caminhos.levitare)"),
    ]:
        if not os.path.exists(path):
            erros.append(f"Arquivo não encontrado: {path}\n  → Verifique o caminho em config.json ({nome})")
    if erros:
        print("\n[ERRO] Problemas encontrados antes de iniciar o ETL:")
        for e in erros:
            print(f"  • {e}")
        raise SystemExit(1)


def _roteiro_bundle(escala_df):
    """Agregados de Roteiro (escala) de um único operador, no formato que o
    dashboard consome (mesmas chaves que as do topo em build_kpis)."""
    def r(df):
        return json.loads(df.to_json(orient="records", date_format="iso"))

    kpis, dia_g, mes_g, veic_g, veic_dia, veic_mes, _meses, _dias = build_escala_aggregations(escala_df)

    if "FAIXA" in escala_df.columns:
        d0100 = escala_df[escala_df["FAIXA"].isin([1, 2])]
        d100p = escala_df[escala_df["FAIXA"] >= 3]
        dist_0_100_veic, dist_0_100_dia, dist_0_100_mes = (
            kpi_grain(d0100, "VEICULO"), kpi_grain(d0100, ["DIA", "VEICULO"]), kpi_grain(d0100, ["MES_KEY", "VEICULO"]))
        dist_100p_veic, dist_100p_dia, dist_100p_mes = (
            kpi_grain(d100p, "VEICULO"), kpi_grain(d100p, ["DIA", "VEICULO"]), kpi_grain(d100p, ["MES_KEY", "VEICULO"]))
    else:
        _empty = pd.DataFrame()
        dist_0_100_veic = dist_0_100_dia = dist_0_100_mes = _empty
        dist_100p_veic = dist_100p_dia = dist_100p_mes = _empty

    return {
        "kpis":             kpis,
        "por_dia":          r(dia_g),
        "por_mes":          r(mes_g),
        "por_veiculo":      r(veic_g),
        "por_veiculo_dia":  r(veic_dia),
        "por_veiculo_mes":  r(veic_mes),
        "dist_0_100_veic":  r(dist_0_100_veic),
        "dist_0_100_dia":   r(dist_0_100_dia),
        "dist_0_100_mes":   r(dist_0_100_mes),
        "dist_100p_veic":   r(dist_100p_veic),
        "dist_100p_dia":    r(dist_100p_dia),
        "dist_100p_mes":    r(dist_100p_mes),
    }


def _reent_bundle(reent, nf_dia_df, nf_mes_df, nf_transp_df, nf_transp_dia_df, total_entregas):
    """Agregados de Reentregas de um único operador, com os denominadores de
    entregas (NF ou paradas Levitare) fornecidos externamente."""
    def r(df):
        return json.loads(df.to_json(orient="records", date_format="iso"))

    total_reent = int(reent["CHAVE_ENTREGA"].nunique())

    reent_transp = reent.groupby("NOME TRANSPORTADORA").agg(
        reentregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("reentregas", ascending=False)
    reent_transp = reent_transp.merge(nf_transp_df, on="NOME TRANSPORTADORA", how="left").fillna(0)
    reent_transp["entregas"] = reent_transp["entregas"].astype(int)
    reent_transp["pct"] = np.where(
        reent_transp["entregas"] > 0,
        round(reent_transp["reentregas"] / reent_transp["entregas"] * 100, 2), 0)

    reent_just = reent.groupby("DESC JUST OC").agg(
        reentregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("reentregas", ascending=False)
    tj = reent_just["reentregas"].sum()
    reent_just["pct"] = round(reent_just["reentregas"] / tj * 100, 2) if tj > 0 else 0

    reent_transp_just = reent.groupby(["NOME TRANSPORTADORA", "DESC JUST OC"]).agg(
        reentregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("reentregas", ascending=False)
    reent_transp_dia = reent.groupby(["DIA", "NOME TRANSPORTADORA"]).agg(
        reentregas=("CHAVE_ENTREGA", "nunique")).reset_index()
    reent_just_dia = reent.groupby(["DIA", "DESC JUST OC"]).agg(
        reentregas=("CHAVE_ENTREGA", "nunique")).reset_index()
    reent_tj_dia = reent.groupby(["DIA", "NOME TRANSPORTADORA", "DESC JUST OC"]).agg(
        reentregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("reentregas", ascending=False)
    reent_dia = reent.groupby("DIA").agg(
        reentregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("DIA")
    reent_mes = reent.groupby("MES_KEY").agg(
        reentregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("MES_KEY")

    # Séries por canal / Fora de Horário (usadas pelas tabelas extras do metas.html)
    if "NOME CANAL" in reent.columns:
        _rc = reent.copy()
        _rc["peso"] = pd.to_numeric(_rc.get("PESO LIQUIDO", 0), errors="coerce").fillna(0)
        reent_canal_dia = _rc.groupby(["DIA", "NOME CANAL"]).agg(
            reentregas=("CHAVE_ENTREGA", "nunique"), peso=("peso", "sum")).reset_index()
        _fh = _rc[_rc["DESC JUST OC"] == JUST_FORA_HORARIO]
        reent_canal_fh_dia = _fh.groupby(["DIA", "NOME CANAL"]).agg(
            reentregas=("CHAVE_ENTREGA", "nunique"), peso=("peso", "sum")).reset_index()
    else:
        reent_canal_dia    = pd.DataFrame(columns=["DIA", "NOME CANAL", "reentregas", "peso"])
        reent_canal_fh_dia = pd.DataFrame(columns=["DIA", "NOME CANAL", "reentregas", "peso"])
    reent_fh_peso_dia = _reent_faixa_peso_dia(reent, JUST_FORA_HORARIO)

    return {
        "reent_kpis": {"reentregas": total_reent, "qtd_entregas_nf": int(total_entregas)},
        "reentregas_transportadora":  r(reent_transp),
        "reentregas_justificativa":   r(reent_just),
        "reentregas_transp_just":     r(reent_transp_just),
        "reentregas_transp_dia":      r(reent_transp_dia),
        "nf_transp_dia":              r(nf_transp_dia_df),
        "reentregas_just_dia":        r(reent_just_dia),
        "reentregas_transp_just_dia": r(reent_tj_dia),
        "reentregas_dia":             r(reent_dia),
        "reentregas_mes":             r(reent_mes),
        "nf_entregas_dia":            r(nf_dia_df),
        "nf_entregas_mes":            r(nf_mes_df),
        "reentregas_canal_dia":       r(reent_canal_dia),
        "reent_canal_fh_dia":         r(reent_canal_fh_dia),
        "reent_fh_peso_dia":          r(reent_fh_peso_dia),
    }


def _reent_placa(reent, nf_op):
    """Reentregas por DIA x transportadora x placa x justificativa e as entregas da NF
    das mesmas placas (só os pares transportadora x placa que tiveram reentrega,
    para não inflar o JSON). % = reentregas / entregas da placa."""
    def r(df):
        return json.loads(df.to_json(orient="records", date_format="iso"))
    chave = ["NOME TRANSPORTADORA", "PLACA"]
    reent_p = reent.groupby(["DIA"] + chave + ["DESC JUST OC"]).agg(
        reentregas=("CHAVE_ENTREGA", "nunique")).reset_index()
    nf_p = nf_op.assign(PLACA=_norm_placa(nf_op["PLACA"]))
    nf_p = nf_p.merge(reent_p[chave].drop_duplicates(), on=chave, how="inner")
    nf_p = nf_p.groupby(["DIA"] + chave).agg(entregas=("CHAVE_ENTREGA", "nunique")).reset_index()
    return r(reent_p), r(nf_p)


def build_segmentos(escala, df_levitare, reentregas, reentregas_levi, nf, nf_levi):
    """Monta os bundles por operador (TIROLEZ e LEVITARE) para o seletor de
    operação nos slides Roteiro e Reentregas. AMBOS já está no topo do JSON."""
    # --- Denominadores de entregas TIROLEZ (a partir da NF) ---
    nf_transp_t     = nf.groupby("NOME TRANSPORTADORA").agg(entregas=("CHAVE_ENTREGA", "nunique")).reset_index()
    nf_transp_dia_t = nf.groupby(["DIA", "NOME TRANSPORTADORA"]).agg(entregas=("CHAVE_ENTREGA", "nunique")).reset_index()
    nf_dia_t        = nf.groupby("DIA").agg(qtd_entregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("DIA")
    nf_mes_t        = nf.groupby("MES_KEY").agg(qtd_entregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("MES_KEY")
    total_t         = int(nf["CHAVE_ENTREGA"].nunique())

    tirolez = _roteiro_bundle(escala)
    tirolez.update(_reent_bundle(reentregas, nf_dia_t, nf_mes_t, nf_transp_t, nf_transp_dia_t, total_t))

    # --- Denominadores de entregas LEVITARE (a partir da NF da empresa Levitare) ---
    levi_dia   = nf_levi.groupby("DIA").agg(qtd_entregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("DIA")
    levi_mes   = nf_levi.groupby("MES_KEY").agg(qtd_entregas=("CHAVE_ENTREGA", "nunique")).reset_index().sort_values("MES_KEY")
    total_l    = int(nf_levi["CHAVE_ENTREGA"].nunique())
    nf_transp_l     = nf_levi.groupby("NOME TRANSPORTADORA").agg(entregas=("CHAVE_ENTREGA", "nunique")).reset_index()
    nf_transp_dia_l = nf_levi.groupby(["DIA", "NOME TRANSPORTADORA"]).agg(entregas=("CHAVE_ENTREGA", "nunique")).reset_index()

    levitare = _roteiro_bundle(df_levitare)
    levitare.update(_reent_bundle(reentregas_levi, levi_dia, levi_mes, nf_transp_l, nf_transp_dia_l, total_l))

    def r(df):
        return json.loads(df.to_json(orient="records", date_format="iso"))
    tirolez["nf_canal_dia"]  = r(_nf_canal_dia(nf))
    levitare["nf_canal_dia"] = r(_nf_canal_dia(nf_levi))
    # Reentrega por placa: só nos bundles; Ambos é a soma dos dois no roteiro.js
    tirolez["reent_placa_dia"],  tirolez["nf_placa_dia"]  = _reent_placa(reentregas, nf)
    levitare["reent_placa_dia"], levitare["nf_placa_dia"] = _reent_placa(reentregas_levi, nf_levi)

    return {"tirolez": tirolez, "levitare": levitare}


def main():
    print("=" * 60)
    print("  PIPELINE ETL - INDICADOR ROTEIRO 2026")
    print("=" * 60)

    _validar_caminhos()

    escala      = load_escala()
    nf_raw      = load_nf_raw()          # lido uma única vez
    nf          = load_nf(nf_raw)
    nf_levi     = load_nf_entregas_levitare(nf_raw)
    reentregas, reentregas_levi = load_ocorrencias(nf_raw, nf)
    canal_lookup = load_clientes_canal()
    nf              = add_canal(nf, canal_lookup)
    nf_levi         = add_canal(nf_levi, canal_lookup)
    reentregas      = add_canal(reentregas, canal_lookup)
    reentregas_levi = add_canal(reentregas_levi, canal_lookup)
    frota_disp, frota_util = load_frota()
    df_levitare = load_levitare()

    # Unifica TIROLEZ + LEVITARE para os slides de Roteiro e Reentregas
    # (Vespertina/Frescal continuam só com a escala TIROLEZ — Levitare não tem essa distinção de ROTA)
    escala_unificada      = pd.concat([escala, df_levitare], ignore_index=True, sort=False)
    reentregas_unificada  = pd.concat([reentregas, reentregas_levi], ignore_index=True, sort=False)

    data = build_kpis(escala_unificada, nf, nf_raw, reentregas_unificada, frota_disp, frota_util,
                       nf_levi=nf_levi)

    # === VESPERTINA ===
    print("[6/6] Processando Vespertina...")
    escala["ROTA"] = escala["ROTA"].astype(str).str.strip().str.upper()
    escala["TRANSPORTADORA - MOTORISTA"] = escala["TRANSPORTADORA - MOTORISTA"].astype(str).str.strip().str.upper()
    vesp    = escala[escala["ROTA"] == "VESPERTINA"].copy()
    vesp_tl = vesp[vesp["TRANSPORTADORA - MOTORISTA"] == "TL"].copy()
    print(f"   -> Vespertina: {len(vesp)} registros | TL: {len(vesp_tl)} registros")

    def r(df):
        return json.loads(df.to_json(orient="records", date_format="iso"))

    v_kpis, v_dia, v_mes, v_veic, v_veic_dia, v_veic_mes, v_meses, v_dias = build_escala_aggregations(vesp)
    data["vesp_kpis"]            = v_kpis
    data["vesp_por_dia"]         = r(v_dia)
    data["vesp_por_mes"]         = r(v_mes)
    data["vesp_por_veiculo"]     = r(v_veic)
    data["vesp_por_veiculo_dia"] = r(v_veic_dia)
    data["vesp_por_veiculo_mes"] = r(v_veic_mes)
    data["filtros"]["meses_vesp"] = v_meses
    data["filtros"]["dias_vesp"]  = v_dias

    _empty_df = pd.DataFrame()
    _empty_kpis = {
        "peso_total": 0, "capac_total": 0, "frete_total": 0,
        "real_kg_total": 0, "ocupacao_total": 0,
        "qtd_veiculos": 0, "qtd_entregas": 0,
        "meta_ocupacao": META_OCUPACAO, "meta_real_kg": META_REAL_KG,
    }

    if len(vesp_tl) > 0:
        tl_kpis, tl_dia, tl_mes, tl_veic, tl_veic_dia, tl_veic_mes, tl_meses, tl_dias = build_escala_aggregations(vesp_tl)
    else:
        tl_kpis = _empty_kpis
        tl_dia = tl_mes = tl_veic = tl_veic_dia = tl_veic_mes = _empty_df

    data["vesp_tl_kpis"]            = tl_kpis
    data["vesp_tl_por_veiculo"]     = r(tl_veic)
    data["vesp_tl_por_veiculo_dia"] = r(tl_veic_dia)
    data["vesp_tl_por_veiculo_mes"] = r(tl_veic_mes)
    data["vesp_tl_por_dia"]         = r(tl_dia)
    data["vesp_tl_por_mes"]         = r(tl_mes)

    # === FRESCAL ===
    fresc = escala[escala["ROTA"] == "FRESCAL"].copy()
    print(f"   -> Frescal: {len(fresc)} registros")
    if len(fresc) == 0:
        rotas = sorted(escala["ROTA"].dropna().unique().tolist())
        print(f"   [AVISO] Nenhuma linha ROTA='FRESCAL'. Valores encontrados: {rotas}")

    if len(fresc) > 0:
        f_kpis, f_dia, f_mes, f_veic, f_veic_dia, f_veic_mes, f_meses, f_dias = \
            build_escala_aggregations(fresc)
    else:
        f_kpis  = _empty_kpis
        f_dia   = f_mes = f_veic = f_veic_dia = f_veic_mes = _empty_df
        f_meses = []
        f_dias  = []

    data["fresc_kpis"]            = f_kpis
    data["fresc_por_dia"]         = r(f_dia)
    data["fresc_por_mes"]         = r(f_mes)
    data["fresc_por_veiculo"]     = r(f_veic)
    data["fresc_por_veiculo_dia"] = r(f_veic_dia)
    data["fresc_por_veiculo_mes"] = r(f_veic_mes)
    data["filtros"]["meses_fresc"] = f_meses
    data["filtros"]["dias_fresc"]  = f_dias

    # === SEGMENTOS POR OPERADOR (seletor TIROLEZ / LEVITARE; AMBOS = topo do JSON) ===
    data["seg"] = build_segmentos(escala, df_levitare, reentregas, reentregas_levi, nf, nf_levi)

    # === CARGAS DEDICADAS (somam nos cartões do Roteiro em Ambos e Tirolez) ===
    data["dedicados"] = build_dedicados(load_dedicados())

    # === PLANEJADO E PENDENTE (rodapé do Roteiro) ===
    data["planejado"] = build_planejado()
    data["pendente"]  = build_pendente()

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    k  = data["kpis"]
    vk = data["vesp_kpis"]
    print(f"\n[OK] JSON salvo em: {OUTPUT_JSON}")
    print(f"     Ocupação={k['ocupacao_total']}% | R$/Kg={k['real_kg_total']}")
    print(f"     Peso ajustado={k['peso_total']:,.0f} kg (+{int((FATOR_PESO-1)*100)}%) | Veículos={k['qtd_veiculos']}")
    print(f"     Reentregas={k['reentregas']} ({k['pct_reentregas']}%) [distinct CHAVE]")
    print(f"     Entregas NF={k['qtd_entregas_nf']}")
    fk = data["fresc_kpis"]
    print(f"     Vespertina: {vk['qtd_veiculos']} veículos | Ocupação={vk['ocupacao_total']}%")
    print(f"     Frescal: {fk['qtd_veiculos']} veículos | Ocupação={fk['ocupacao_total']}%")
    print("=" * 60)


class _Tee:
    """Escreve na tela e no pipeline.log ao mesmo tempo."""
    def __init__(self, *streams):
        self.streams = streams
    def write(self, texto):
        for st in self.streams:
            st.write(texto)
            st.flush()
        return len(texto)
    def flush(self):
        for st in self.streams:
            st.flush()


if __name__ == "__main__":
    # A janela do .bat mostra as etapas; o pipeline.log guarda a mesma saída
    # (inclusive o erro) para quando o .bat roda oculto pelo .vbs.
    for _st in (sys.stdout, sys.stderr):
        try:
            _st.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    # Sem "with": o traceback de um erro é impresso depois que main() sai,
    # e o log precisa continuar aberto até lá (o Python fecha ao terminar).
    _log = open(os.path.join(ETL_DIR, "pipeline.log"), "w", encoding="utf-8")
    sys.stdout = _Tee(sys.__stdout__, _log)
    sys.stderr = _Tee(sys.__stderr__, _log)
    main()
