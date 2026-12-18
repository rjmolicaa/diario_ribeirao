import asyncio
import os
import re
import time
from pathlib import Path
from google import genai
from google.genai.errors import ServerError, ClientError
from pypdf import PdfReader
from playwright.async_api import async_playwright

URL_PORTAL = "https://cespro.com.br/visualizarDiarioOficial.php?cdMunicipio=9314"
PASTA_SAIDA = Path("./edicoes_diario")
PALAVRAS_CHAVE = ["licitacao", "nomeacao", "portaria", "decreto"]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def extrair_texto_pdf(caminho_pdf: Path) -> str:
    reader = PdfReader(str(caminho_pdf))
    partes = []
    for i, page in enumerate(reader.pages, start=1):
        txt = page.extract_text() or ""
        partes.append(f"--- Pagina {i} ---\n{txt}")
    return "\n".join(partes)


async def abrir_pagina_com_tentativas(page, url: str, tentativas: int = 3):
    ultimo_erro = None
    for tentativa in range(1, tentativas + 1):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            await page.wait_for_timeout(3000)
            return
        except Exception as erro:
            ultimo_erro = erro
            print(f"Tentativa {tentativa}/{tentativas} falhou ({erro}).")
            await asyncio.sleep(3)
    raise ultimo_erro


async def obter_edicao_mais_recente_e_conteudo() -> tuple[str, str]:
    PASTA_SAIDA.mkdir(parents=True, exist_ok=True)
    titulo_edicao = "Edicao mais recente"
    texto_extraido = ""

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        context = await browser.new_context(
            accept_downloads=True,
            user_agent=USER_AGENT,
            locale="pt-BR",
        )
        page = await context.new_page()

        await abrir_pagina_com_tentativas(page, URL_PORTAL)

        seletor_leitura = page.locator("a, button").filter(
            has_text=re.compile(r"Leitura Digital|Download", re.I)
        )
        if await seletor_leitura.count() == 0:
            await browser.close()
            raise RuntimeError("Nao foi possivel localizar links de Leitura Digital ou Download.")

        primeiro_link = seletor_leitura.first
        bloco_pai = await primeiro_link.locator("xpath=ancestor::*[self::tr or self::div or self::li][1]").inner_text()
        linhas_bloco = [ln.strip() for ln in bloco_pai.splitlines() if ln.strip()]
        if linhas_bloco:
            titulo_edicao = " | ".join(linhas_bloco[:2])

        download_concluido = False
        try:
            async with page.expect_download(timeout=10000) as download_info:
                await primeiro_link.click()
            download = await download_info.value
            arquivo_salvo = PASTA_SAIDA / download.suggested_filename
            await download.save_as(str(arquivo_salvo))
            download_concluido = True

            if arquivo_salvo.suffix.lower() == ".pdf":
                texto_extraido = extrair_texto_pdf(arquivo_salvo)
            else:
                texto_extraido = arquivo_salvo.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            await page.wait_for_timeout(5000)
            if not download_concluido:
                if len(context.pages) > 1:
                    leitor_page = context.pages[-1]
                    await leitor_page.wait_for_load_state("domcontentloaded", timeout=30000)
                    await leitor_page.wait_for_timeout(3000)
                else:
                    leitor_page = page

                textos_frames = []
                for frame in leitor_page.frames:
                    try:
                        corpo_frame = (await frame.locator("body").inner_text(timeout=3000)).strip()
                        if len(corpo_frame) > 200:
                            textos_frames.append(corpo_frame)
                    except Exception:
                        continue

                if textos_frames:
                    texto_extraido = "\n\n".join(textos_frames)
                else:
                    texto_extraido = (await leitor_page.locator("body").inner_text()).strip()

        await browser.close()

    return titulo_edicao, texto_extraido


def resumir_com_gemini(titulo: str, conteudo: str) -> str:
    client = genai.Client()
    conteudo_limitado = conteudo[:120000]
    termo_str = ", ".join(PALAVRAS_CHAVE)

    prompt = f"""
Voce e um assistente de monitoramento do Diario Oficial de Ribeirao Preto.
Edicao identificada: {titulo}
Palavras-chave de interesse: {termo_str}

Com base no texto abaixo, entregue:
1. De atencao principalmente, mas nao exclusivamente a assuntos ligados a Secretaria da Fazenda, ainda que nao esteja explicitamente dizendo que e um assunto relevante e essa secretaria
2. Um resumo executivo objetivo das principais publicacoes (decretos, portarias, licitacoes, nomeacoes e avisos relevantes).
3. Uma secao destacando ocorrencias relacionadas as palavras-chave ({termo_str}), citando quando possivel a secretaria/orgao e o resumo do item.
4. Se o texto parecer incompleto ou apenas um cabecalho/leitor sem o miolo do diario, informe isso claramente.

TEXTO DO DIARIO:
{conteudo_limitado}
"""
    modelos = ["gemini-3.5-flash-lite", "gemini-flash-latest", "gemini-2.5-flash"]
    esperas = [3, 6, 10]

    for modelo in modelos:
        for tentativa, segundos in enumerate(esperas, start=1):
            try:
                resposta = client.models.generate_content(model=modelo, contents=prompt)
                return resposta.text or "Sem resposta do modelo."
            except ServerError:
                if tentativa < len(esperas):
                    time.sleep(segundos)
            except ClientError as erro:
                if getattr(erro, "code", None) in (404, 429):
                    break
                raise

    raise RuntimeError("Todos os modelos falharam por sobrecarga ou indisponibilidade.")


async def main():
    titulo, texto = await obter_edicao_mais_recente_e_conteudo()
    print(f"=== {titulo} ===")
    print(f"Caracteres extraidos: {len(texto)}\n")

    if len(texto.strip()) < 150:
        print("Aviso: Pouco ou nenhum texto extraido do leitor.")
        return

    resumo = resumir_com_gemini(titulo, texto)
    print(resumo)

    arquivo_resumo = PASTA_SAIDA / "ultimo_resumo.txt"
    arquivo_resumo.write_text(f"{titulo}\n\n{resumo}", encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
