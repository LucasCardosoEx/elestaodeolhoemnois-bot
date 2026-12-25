import json
import os
import sqlite3
import time

TIPOS = {
    "jogo_novo": "🛒 Jogo novo na biblioteca",
    "jogando": "🎮 Começou a jogar",
    "conquista": "🏆 Conquistas",
    "screenshot": "📸 Prints (screenshots)",
    "wishlist": "⭐ Lista de desejos",
    "sessao": "⏱️ Sessões de jogo (quanto tempo jogou)",
    "promocao": "🔻 Promoções da lista de desejos",
}
PADRAO_ATIVIDADES = list(TIPOS)
# Nas famílias: compras e promoções de jogos com Family Share
PADRAO_FAMILIA = ["jogo_novo", "promocao"]
# Tipos criados depois da primeira versão: entram ligados em quem já tinha configuração salva
TIPOS_NOVOS = {"sessao": ["atividades"], "promocao": ["atividades", "familia"]}

def quem(u) -> str:
    """Menção do Discord se a pessoa tiver, senão o nome cadastrado."""
    if u["discord_id"]:
        return f"<@{u['discord_id']}>"
    return f"**{u['nome'] or 'alguém'}**"


SCHEMA = """
CREATE TABLE IF NOT EXISTS config (chave TEXT PRIMARY KEY, valor TEXT);
CREATE TABLE IF NOT EXISTS familias (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nome TEXT UNIQUE COLLATE NOCASE NOT NULL,
    canal_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS usuarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    discord_id INTEGER,             -- vazio = pessoa sem Discord; pode repetir (várias contas Steam)
    nome TEXT,
    steamid TEXT UNIQUE NOT NULL,
    familia_id INTEGER REFERENCES familias(id) ON DELETE SET NULL,
    registrado_em INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS vistos (
    steamid TEXT, tipo TEXT, chave TEXT,
    PRIMARY KEY (steamid, tipo, chave)
);
CREATE TABLE IF NOT EXISTS estado (
    steamid TEXT, chave TEXT, valor TEXT,
    PRIMARY KEY (steamid, chave)
);
CREATE TABLE IF NOT EXISTS apps (
    appid INTEGER PRIMARY KEY,
    nome TEXT, header TEXT, preco TEXT,
    family INTEGER,          -- 1 = tem, 0 = não tem, NULL = não deu pra verificar
    override INTEGER,        -- definido manualmente com /familyshare definir
    verificado_em INTEGER
);
CREATE TABLE IF NOT EXISTS eventos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    quando INTEGER, discord_id INTEGER, steamid TEXT, tipo TEXT,
    appid INTEGER, jogo TEXT, detalhe TEXT, family INTEGER,
    imagem TEXT, url TEXT
);
CREATE INDEX IF NOT EXISTS idx_eventos_quando ON eventos(quando);
CREATE TABLE IF NOT EXISTS steam_tempo (      -- minutos jogados por dia (pro resumo semanal)
    steamid TEXT, dia TEXT, appid INTEGER, nome TEXT, minutos INTEGER,
    PRIMARY KEY (steamid, dia, appid)
);
CREATE TABLE IF NOT EXISTS steam_conquistas ( -- conquistas por dia (pro resumo semanal)
    steamid TEXT, dia TEXT, n INTEGER,
    PRIMARY KEY (steamid, dia)
);
"""


class DB:
    def __init__(self, caminho: str):
        os.makedirs(os.path.dirname(caminho) or ".", exist_ok=True)
        self.caminho = caminho
        self.con = sqlite3.connect(caminho)
        self.con.row_factory = sqlite3.Row
        self._migrar_usuarios()
        self.con.execute("PRAGMA foreign_keys = ON")
        self.con.executescript(SCHEMA)
        self.con.commit()

    def _migrar_usuarios(self):
        """Atualiza bancos de versões antigas para o formato atual:
        uma linha por conta Steam, Discord opcional e podendo repetir."""
        tabela = self.con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='usuarios'").fetchone()
        if not tabela:
            return
        colunas = [r["name"] for r in self.con.execute("PRAGMA table_info(usuarios)")]
        if "id" in colunas and "discord_id INTEGER UNIQUE" not in tabela["sql"]:
            return
        nome = "nome" if "nome" in colunas else "NULL"
        self.con.executescript(f"""
            ALTER TABLE usuarios RENAME TO usuarios_antigo;
            CREATE TABLE usuarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                discord_id INTEGER,
                nome TEXT,
                steamid TEXT UNIQUE NOT NULL,
                familia_id INTEGER REFERENCES familias(id) ON DELETE SET NULL,
                registrado_em INTEGER NOT NULL
            );
            INSERT INTO usuarios(discord_id, nome, steamid, familia_id, registrado_em)
                SELECT discord_id, {nome}, steamid, familia_id, registrado_em FROM usuarios_antigo;
            DROP TABLE usuarios_antigo;
        """)
        self.con.commit()

    def _q(self, sql, params=()):
        cur = self.con.execute(sql, params)
        self.con.commit()
        return cur

    # ---------- config ----------
    def get_config(self, chave, padrao=None):
        r = self._q("SELECT valor FROM config WHERE chave=?", (chave,)).fetchone()
        return json.loads(r["valor"]) if r else padrao

    def set_config(self, chave, valor):
        self._q(
            "INSERT INTO config(chave, valor) VALUES(?, ?) "
            "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
            (chave, json.dumps(valor)),
        )

    # ---------- famílias ----------
    def criar_familia(self, nome, canal_id):
        self._q("INSERT INTO familias(nome, canal_id) VALUES(?, ?)", (nome, canal_id))

    def editar_familia(self, nome, canal_id) -> bool:
        return self._q("UPDATE familias SET canal_id=? WHERE nome=?", (canal_id, nome)).rowcount > 0

    def remover_familia(self, nome) -> bool:
        return self._q("DELETE FROM familias WHERE nome=?", (nome,)).rowcount > 0

    def familia(self, nome):
        return self._q("SELECT * FROM familias WHERE nome=?", (nome,)).fetchone()

    def familias(self):
        return self._q("SELECT * FROM familias ORDER BY nome").fetchall()

    # ---------- usuários ----------
    _SELECT_USUARIO = (
        "SELECT u.*, f.nome AS familia_nome, f.canal_id AS familia_canal "
        "FROM usuarios u LEFT JOIN familias f ON f.id = u.familia_id"
    )

    def salvar_usuario(self, id_existente, discord_id, nome, steamid, familia_id):
        """Cria ou atualiza. registrado_em só muda se a conta Steam mudar
        (é o "corte" pra não anunciar coisa de antes do registro)."""
        agora = int(time.time())
        if id_existente is None:
            self._q("INSERT INTO usuarios(discord_id, nome, steamid, familia_id, registrado_em) "
                    "VALUES(?, ?, ?, ?, ?)", (discord_id, nome, steamid, familia_id, agora))
            return
        antigo = self._q("SELECT steamid FROM usuarios WHERE id=?", (id_existente,)).fetchone()
        if antigo and antigo["steamid"] != steamid:
            self.limpar_estado(antigo["steamid"])
            self._q("UPDATE usuarios SET steamid=?, registrado_em=? WHERE id=?", (steamid, agora, id_existente))
        self._q("UPDATE usuarios SET discord_id=?, nome=?, familia_id=? WHERE id=?",
                (discord_id, nome, familia_id, id_existente))

    def mover(self, steamid, familia_id) -> bool:
        return self._q("UPDATE usuarios SET familia_id=? WHERE steamid=?", (familia_id, steamid)).rowcount > 0

    def contas_do_discord(self, discord_id):
        return self._q(self._SELECT_USUARIO + " WHERE u.discord_id=?", (discord_id,)).fetchall()

    def usuario_por_steam(self, steamid):
        return self._q(self._SELECT_USUARIO + " WHERE u.steamid=?", (steamid,)).fetchone()

    def usuarios(self):
        return self._q(self._SELECT_USUARIO + " ORDER BY f.nome, u.nome, u.discord_id").fetchall()

    def remover_usuario(self, steamid) -> bool:
        if not self.usuario_por_steam(steamid):
            return False
        self.limpar_estado(steamid)
        self._q("DELETE FROM usuarios WHERE steamid=?", (steamid,))
        return True

    def limpar_estado(self, steamid):
        self._q("DELETE FROM vistos WHERE steamid=?", (steamid,))
        self._q("DELETE FROM estado WHERE steamid=?", (steamid,))

    # ---------- coisas já vistas / estado ----------
    def vistos(self, steamid, tipo, prefixo=None) -> set:
        if prefixo:
            rows = self._q(
                "SELECT chave FROM vistos WHERE steamid=? AND tipo=? AND chave LIKE ?",
                (steamid, tipo, prefixo + "%"),
            )
        else:
            rows = self._q("SELECT chave FROM vistos WHERE steamid=? AND tipo=?", (steamid, tipo))
        return {r["chave"] for r in rows}

    def add_vistos(self, steamid, tipo, chaves):
        self.con.executemany(
            "INSERT OR IGNORE INTO vistos(steamid, tipo, chave) VALUES(?, ?, ?)",
            [(steamid, tipo, str(c)) for c in chaves],
        )
        self.con.commit()

    def get_estado(self, steamid, chave, padrao=None):
        r = self._q("SELECT valor FROM estado WHERE steamid=? AND chave=?", (steamid, chave)).fetchone()
        return json.loads(r["valor"]) if r else padrao

    def set_estado(self, steamid, chave, valor):
        self._q(
            "INSERT INTO estado(steamid, chave, valor) VALUES(?, ?, ?) "
            "ON CONFLICT(steamid, chave) DO UPDATE SET valor=excluded.valor",
            (steamid, chave, json.dumps(valor)),
        )

    # ---------- cache de jogos ----------
    def get_app(self, appid):
        return self._q("SELECT * FROM apps WHERE appid=?", (appid,)).fetchone()

    def salvar_app(self, appid, nome, header, preco, family, verificado_em=None):
        self._q(
            "INSERT INTO apps(appid, nome, header, preco, family, verificado_em) VALUES(?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(appid) DO UPDATE SET nome=COALESCE(excluded.nome, apps.nome), "
            "header=COALESCE(excluded.header, apps.header), preco=excluded.preco, "
            "family=COALESCE(excluded.family, apps.family), verificado_em=excluded.verificado_em",
            (appid, nome, header, preco, family, verificado_em or int(time.time())),
        )

    def set_override(self, appid, valor):
        self._q("INSERT OR IGNORE INTO apps(appid) VALUES(?)", (appid,))
        self._q("UPDATE apps SET override=? WHERE appid=?", (valor, appid))

    # ---------- histórico ----------
    def registrar_evento(self, discord_id, steamid, tipo, appid, jogo, detalhe, family, imagem, url):
        self._q(
            "INSERT INTO eventos(quando, discord_id, steamid, tipo, appid, jogo, detalhe, family, imagem, url) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (int(time.time()), discord_id, steamid, tipo, appid, jogo, detalhe, family, imagem, url),
        )

    def historico(self, steamid=None, tipo=None, limite=10):
        sql, params = "SELECT * FROM eventos WHERE 1=1", []
        if steamid:
            sql += " AND steamid=?"
            params.append(steamid)
        if tipo:
            sql += " AND tipo=?"
            params.append(tipo)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limite)
        return self._q(sql, params).fetchall()

    def aplicar_tipos_novos(self):
        """Liga os tipos de aviso novos pra quem já tinha salvo /config eventos antes deles existirem."""
        feitos = set(self.get_config("tipos_novos_aplicados", []))
        for tipo, destinos in TIPOS_NOVOS.items():
            if tipo in feitos:
                continue
            for destino in destinos:
                lista = self.get_config(f"eventos_{destino}")
                if lista is not None and tipo not in lista:
                    self.set_config(f"eventos_{destino}", sorted(lista + [tipo]))
            feitos.add(tipo)
        self.set_config("tipos_novos_aplicados", sorted(feitos))

    # ---------- quem tem cada jogo ----------
    def donos(self, appid):
        """Contas registradas que têm o jogo na biblioteca (pela última leitura do bot)."""
        return self._q(self._SELECT_USUARIO + " JOIN vistos v ON v.steamid = u.steamid "
                       "AND v.tipo = 'jogo' AND v.chave = ? ORDER BY f.nome", (str(appid),)).fetchall()

    # ---------- resumo semanal ----------
    def somar_tempo(self, steamid, dia, appid, nome, minutos):
        self._q("INSERT INTO steam_tempo VALUES(?, ?, ?, ?, ?) ON CONFLICT(steamid, dia, appid) "
                "DO UPDATE SET minutos = minutos + excluded.minutos, nome = COALESCE(excluded.nome, nome)",
                (steamid, dia, appid, nome, minutos))

    def somar_conquistas(self, steamid, dia, n):
        self._q("INSERT INTO steam_conquistas VALUES(?, ?, ?) ON CONFLICT(steamid, dia) "
                "DO UPDATE SET n = n + excluded.n", (steamid, dia, n))

    def tempo_periodo(self, ini, fim):
        return self._q("SELECT steamid, appid, MAX(nome) nome, SUM(minutos) minutos FROM steam_tempo "
                       "WHERE dia BETWEEN ? AND ? GROUP BY steamid, appid", (ini, fim)).fetchall()

    def conquistas_periodo(self, ini, fim):
        return {r["steamid"]: r["n"] for r in self._q(
            "SELECT steamid, SUM(n) n FROM steam_conquistas WHERE dia BETWEEN ? AND ? GROUP BY steamid",
            (ini, fim))}

    def compras_periodo(self, ts_ini, ts_fim):
        return {r["steamid"]: r["n"] for r in self._q(
            "SELECT steamid, COUNT(*) n FROM eventos WHERE tipo = 'jogo_novo' AND appid IS NOT NULL "
            "AND quando >= ? AND quando < ? GROUP BY steamid", (ts_ini, ts_fim))}

    def backup(self, destino):
        alvo = sqlite3.connect(destino)
        with alvo:
            self.con.backup(alvo)
        alvo.close()
