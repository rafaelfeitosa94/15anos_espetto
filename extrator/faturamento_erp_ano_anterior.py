"""
Troca o faturamento por loja/dia de data/ano_anterior.json (15/10 a 30/11/2025) pelo faturamento do ERP (Panorama),
as mesmas fontes da query de vendas do coletor, como a procedure faz em 2026:

  Espetto           master.dbo.vw_faturamento_espetto_CORRIGIDA3_cupom (faturamento e cupons por loja/dia)
  Cabo Frio Collab  master.dbo.mane_2025_mais1 (loja MAN COLLAB CABO FRIO)
  Península         bd_peninsula_frest.dbo.BD_VENDAS.TOT_PAGO (= view faturamento_peninsula)
  Grande Rio e      bd_espetto.dbo.[BD VENDAS].[Faturamento Bruto] (salão + delivery, como as duas consultas da
  Carrefour Caxias  query do ERP), só nos dias em que a loja ainda não estava no Degust

As comandas das lojas Espetto passam a ser os cupons da view (contagem de controles por loja/dia/tipo).
Clientes (7º campo de cada linha de vendas) = TC do ERP: TC das views, QTE_PESS (Península) e
TOTAL CLIENTES + CLIENTES DELIVERY (BD VENDAS); por loja e dia vale o maior entre esse TC e a "TC P/ PAG" (cada
pagamento = 1 cliente; query tc_pag do B.I., Espetto e Cabo Frio Collab), como o Panorama do ERP desde 03/12/2026.
Comandas > R$ 250 (pela comanda) não mudam.

  python extrator/faturamento_erp_ano_anterior.py
"""
import datetime as dt
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from atualizar_dados import BASE, ROOT, connect, fetch, load_env, norm  # noqa: E402

SQL_ESPETTO = """
SELECT LOJA AS loja, CAST(DATA_HORA AS date) AS data, SUM(FATURAMENTO) AS fat, SUM(cupom) AS cup, SUM(TC) AS cli
FROM master.dbo.vw_faturamento_espetto_CORRIGIDA3_cupom
WHERE DATA_HORA >= ? AND DATA_HORA <= ?
GROUP BY LOJA, CAST(DATA_HORA AS date)
"""
SQL_MANE = """
SELECT 'MAN CABO FRIO COLLAB' AS loja, CAST(DATA_HORA AS date) AS data, SUM(FATURAMENTO) AS fat, NULL AS cup, SUM(TC) AS cli
FROM master.dbo.mane_2025_mais1
WHERE LOJA = 'MAN COLLAB CABO FRIO' AND DATA_HORA >= ? AND DATA_HORA <= ?
GROUP BY CAST(DATA_HORA AS date)
"""
SQL_PENINSULA = """
SELECT N'ESP PENÍNSULA' AS loja, TRY_CONVERT(date, DATA, 103) AS data, SUM(TOT_PAGO) AS fat, NULL AS cup, SUM(QTE_PESS) AS cli
FROM bd_peninsula_frest.dbo.BD_VENDAS
WHERE TRY_CONVERT(date, DATA, 103) >= ? AND TRY_CONVERT(date, DATA, 103) <= ?
GROUP BY TRY_CONVERT(date, DATA, 103)
"""
SQL_BD_VENDAS = """
SELECT P.LOJA AS loja, CAST(P.DATA AS date) AS data, SUM(P.[Faturamento Bruto]) AS fat, NULL AS cup,
       SUM(ISNULL(P.[TOTAL CLIENTES], 0) + ISNULL(P.[CLIENTES DELIVERY], 0)) AS cli
FROM (SELECT DISTINCT LOJA, DATA, [Faturamento Bruto], DELIVERY, [TOTAL CLIENTES], [CLIENTES DELIVERY] FROM bd_espetto.dbo.[BD VENDAS]
      WHERE DATA >= ? AND DATA <= ? AND LOJA IN ('ESP GRANDE RIO', 'ESP CAXIAS CARREFOUR')) P
GROUP BY P.LOJA, CAST(P.DATA AS date)
"""

# "TC P/ PAG" (query tc_pag do B.I.): pagamentos por loja e dia, todos os tipos de venda.
SQL_PAG_ESPETTO = """
SELECT l.lojas AS loja, CAST(p.dataVenda AS date) AS data, COUNT(p.controle) AS pag
FROM bd_espetto_2025.dbo.BD_PAGAMENTOS_V2 p
JOIN bd_espetto_2025.dbo.BD_LOJAS_DEGUST l ON l.id = p.codLoja
WHERE p.cancelada = 'N' AND p.receita <> 'cortesia' AND p.receita <> '(IFOOD) OUTROS'
  AND p.dataVenda >= ? AND p.dataVenda <= ?
GROUP BY l.lojas, CAST(p.dataVenda AS date)
"""
SQL_PAG_MANE = """
SELECT 'MAN CABO FRIO COLLAB' AS loja, CAST(dataVenda AS date) AS data, COUNT(controle) AS pag
FROM bd_mane_2025.dbo.BD_PAGAMENTOS_V2
WHERE codLoja = 13 AND cancelada = 'N' AND receita <> 'cortesia' AND receita <> '(IFOOD) OUTROS'
  AND dataVenda >= ? AND dataVenda <= ?
GROUP BY CAST(dataVenda AS date)
"""


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    arq = ROOT / 'data' / 'ano_anterior.json'
    aa = json.loads(arq.read_text(encoding='utf-8'))
    lojas = json.loads((BASE / 'lojas.json').read_text(encoding='utf-8'))
    idx_loja = {norm(l['codigo']): i for i, l in enumerate(lojas)}
    idx_dia = {d: i for i, d in enumerate(aa['dias'])}
    per = (aa['periodo']['inicio'], aa['periodo']['fim'])

    cn = connect(load_env())
    erp = {}
    for nome, sql in [('Espetto', SQL_ESPETTO), ('Mané', SQL_MANE), ('Península', SQL_PENINSULA),
                      ('BD VENDAS', SQL_BD_VENDAS)]:
        for r in fetch(cn, sql, per, nome):
            li = idx_loja.get(norm(r.loja))
            d = r.data.isoformat() if r.data else None
            if li is None or d not in idx_dia:
                continue
            # BD VENDAS só entra onde não há dado do Degust
            if nome == 'BD VENDAS' and (li, idx_dia[d]) in erp:
                continue
            erp[(li, idx_dia[d])] = (round(float(r.fat or 0), 2), None if r.cup is None else int(r.cup), nome,
                                     int(r.cli or 0))
    pag = {}
    for nome, sql in [('P/PAG Espetto', SQL_PAG_ESPETTO), ('P/PAG Mané', SQL_PAG_MANE)]:
        for r in fetch(cn, sql, per, nome):
            li = idx_loja.get(norm(r.loja))
            d = r.data.isoformat() if r.data else None
            if li is not None and d in idx_dia:
                pag[(li, idx_dia[d])] = pag.get((li, idx_dia[d]), 0) + int(r.pag or 0)
    cn.close()

    antes = {}
    for v in aa['vendas']:
        a = antes.setdefault(v[0], [0.0])
        a[0] += v[2]
        del v[6:]
        v.append(0)   # [6] = clientes (TC do ERP)
        e = erp.get((v[0], v[1]))
        if not e:
            continue
        fat, cup, nome, cli = e
        if nome == 'BD VENDAS' and v[3] != 0:   # dia com comandas veio do Degust: não troca pela BD VENDAS
            continue
        v[6] = cli
        v[2] = fat
        if cup is not None and v[3] > 0:
            v[3] = cup
    tem = {(v[0], v[1]) for v in aa['vendas']}
    novas = [[li, di, fat, 0, 0, 0, cli] for (li, di), (fat, cup, nome, cli) in erp.items() if (li, di) not in tem and fat]
    aa['vendas'] = sorted(aa['vendas'] + novas, key=lambda v: (v[0], v[1]))
    for v in aa['vendas']:   # clientes: o maior entre o TC e a "TC P/ PAG" do dia
        v[6] = max(v[6], pag.get((v[0], v[1]), 0))
    aa['faturamento_erp_em'] = dt.datetime.now().astimezone().isoformat(timespec='seconds')
    arq.write_text(json.dumps(aa, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')

    depois = {}
    for v in aa['vendas']:
        depois[v[0]] = depois.get(v[0], 0) + v[2]
    for li in sorted(depois):
        logging.info('%-28s R$ %12.2f -> R$ %12.2f', lojas[li]['codigo'], antes.get(li, [0])[0], depois[li])
    if novas:
        logging.info('%d dias novos (sem linha antes)', len(novas))


if __name__ == '__main__':
    main()
