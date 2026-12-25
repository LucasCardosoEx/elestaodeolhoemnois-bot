from dataclasses import dataclass, field
from datetime import datetime, timezone

import discord

from steam_api import LOJA, header_padrao

CORES = {
    "jogo_novo": 0x2ECC71,
    "jogando": 0x1B9AF5,
    "conquista": 0xF1C40F,
    "screenshot": 0x9B59B6,
    "wishlist": 0xE67E22,
    "sessao": 0x1B9AF5,
    "promocao": 0xE74C3C,
}


@dataclass
class Evento:
    tipo: str
    steamid: str
    discord_id: int | None
    appid: int | None
    jogo: str                      # nome de reserva, caso a loja não responda
    titulo: str                    # aceita {persona} e {jogo}
    descricao: str = ""
    imagem: str | None = None      # imagem grande (print)
    imagens: list = field(default_factory=list)  # prints extras: viram galeria no mesmo card
    thumb: str | None = None
    url: str | None = None
    campos: list = field(default_factory=list)
    detalhe: str = ""              # texto curto pro histórico
    conteudo_familia: str | None = None


def texto_family(fam, manual=False) -> str:
    t = {1: "✅", 0: "❌"}.get(fam, "❔")
    return f"{t} **Family Share**" + (" *(manual)*" if manual else "")


def montar_embed(ev: Evento, perfil: dict | None, nome_jogo: str, app, fam, familia_nome=None) -> discord.Embed:
    persona = (perfil or {}).get("nome", "Alguém")
    loja = f"{LOJA}/app/{ev.appid}" if ev.appid else None
    descricao = ev.descricao
    if ev.appid and ev.tipo in ("jogo_novo", "wishlist"):
        manual = app is not None and app["override"] is not None
        descricao = (descricao + "\n\n" if descricao else "") + texto_family(fam, manual)
    e = discord.Embed(
        title=ev.titulo.format(persona=persona, jogo=nome_jogo)[:256],
        description=descricao[:4000] or None,
        color=CORES.get(ev.tipo, 0x5865F2),
        url=ev.url or loja,
        timestamp=datetime.now(timezone.utc),
    )
    if perfil:
        e.set_author(name=persona, icon_url=perfil.get("avatar"), url=perfil.get("url"))

    header = (app["header"] if app and app["header"] else None) or (header_padrao(ev.appid) if ev.appid else None)
    if ev.imagem:
        e.set_image(url=ev.imagem)
        if header:
            e.set_thumbnail(url=ev.thumb or header)
    elif ev.tipo in ("jogo_novo", "wishlist") and header:
        e.set_image(url=header)
    elif ev.thumb or header:
        e.set_thumbnail(url=ev.thumb or header)

    for nome, valor in ev.campos:
        e.add_field(name=nome, value=valor, inline=True)
    if app and app["preco"] and ev.tipo in ("jogo_novo", "wishlist"):
        e.add_field(name="💰 Preço na loja", value=app["preco"], inline=True)

    e.set_footer(text=f"Família {familia_nome}" if familia_nome else "Atividades Steam")
    return e


def montar_embeds(ev: Evento, *args, **kwargs) -> list[discord.Embed]:
    """Card principal + até 3 extras com a mesma URL: o Discord junta tudo numa galeria 2x2."""
    principal = montar_embed(ev, *args, **kwargs)
    extras = [discord.Embed(url=principal.url).set_image(url=img) for img in ev.imagens[:3]]
    return [principal] + extras


def card_jogo(appid, nome, app, fam) -> discord.Embed:
    """Card compacto de um jogo, pra quando vários chegam juntos (compras, lista de desejos)."""
    manual = app is not None and app["override"] is not None
    preco = app["preco"] if app and app["preco"] else None
    e = discord.Embed(
        title=nome[:256], url=f"{LOJA}/app/{appid}",
        description=texto_family(fam, manual) + (f" · {preco}" if preco else ""),
        color={1: 0x2ECC71, 0: 0xE74C3C}.get(fam, 0x95A5A6),
    )
    e.set_thumbnail(url=(app["header"] if app and app["header"] else None) or header_padrao(appid))
    return e


def layout_lote(titulo: str, itens: list, cor: int, rodape: str) -> discord.ui.LayoutView:
    """Mensagem no formato novo do Discord (Components V2): um bloco com o título
    e uma linha por jogo, cada uma com a capa pequena do lado. itens = [(texto, url_capa)]."""
    filhos = [discord.ui.TextDisplay(titulo), discord.ui.Separator()]
    for texto, capa in itens:
        filhos.append(discord.ui.Section(texto, accessory=discord.ui.Thumbnail(capa)))
    filhos.append(discord.ui.TextDisplay(f"-# {rodape}"))
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(*filhos, accent_colour=cor))
    return view
