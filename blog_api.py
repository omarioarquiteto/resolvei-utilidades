from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import bleach
import requests
from bs4 import BeautifulSoup
from fastapi import APIRouter, File, Header, HTTPException, UploadFile
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/blog", tags=["blog"])
logger = logging.getLogger(__name__)

BLOG_ADMIN_UID = os.getenv("BLOG_ADMIN_UID", "").strip()
BLOG_ADMIN_EMAIL = os.getenv("BLOG_ADMIN_EMAIL", "").strip().lower()
FIREBASE_PROJECT_ID = os.getenv("FIREBASE_PROJECT_ID", "").strip()
FIREBASE_STORAGE_BUCKET = os.getenv(
    "FIREBASE_STORAGE_BUCKET",
    f"{FIREBASE_PROJECT_ID}.firebasestorage.app" if FIREBASE_PROJECT_ID else "",
).strip()

MAX_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
}
ALLOWED_TAGS = {
    "p", "br", "strong", "b", "em", "i", "u", "s",
    "h2", "h3", "h4", "ul", "ol", "li",
    "blockquote", "a", "img", "figure", "figcaption", "hr",
}
ALLOWED_ATTRIBUTES = {
    "a": ["href", "title", "target", "rel"],
    "img": ["src", "alt", "title", "width", "height"],
    "figure": ["class"],
}
ALLOWED_PROTOCOLS = {"http", "https", "mailto"}


class BlogPostInput(BaseModel):
    title: str = Field(min_length=3, max_length=140)
    slug: str = Field(min_length=3, max_length=120)
    category: str = Field(default="Outros produtos", max_length=60)
    excerpt: str = Field(default="", max_length=320)
    cover_image: str = Field(default="", alias="coverImage", max_length=2048)
    product_link: str = Field(default="", alias="productLink", max_length=2048)
    body_html: str = Field(default="", alias="bodyHtml", max_length=200000)
    tags: list[str] = Field(default_factory=list)
    seo_title: str = Field(default="", alias="seoTitle", max_length=160)
    seo_description: str = Field(default="", alias="seoDescription", max_length=240)
    technical_score: float | None = Field(default=None, alias="technicalScore", ge=0, le=10)
    verdict: str = Field(default="", max_length=80)
    score_summary: str = Field(default="", alias="scoreSummary", max_length=1600)
    score_confidence: str = Field(default="", alias="scoreConfidence", max_length=40)
    score_criteria: list[dict[str, Any]] = Field(default_factory=list, alias="scoreCriteria")
    highlights: list[Any] = Field(default_factory=list)
    limitations: list[Any] = Field(default_factory=list)
    specs: list[dict[str, Any]] = Field(default_factory=list)
    sources: list[dict[str, Any]] = Field(default_factory=list)
    product_gallery: list[str] = Field(default_factory=list, alias="productGallery")
    status: str = Field(default="draft")

    class Config:
        allow_population_by_field_name = True


class ReviewGenerateInput(BaseModel):
    product_link: str = Field(alias="productLink", min_length=8, max_length=2048)
    notes: str = Field(default="", max_length=8000)

    class Config:
        allow_population_by_field_name = True


class ReviewCommentInput(BaseModel):
    body: str = Field(min_length=1, max_length=1200)


def _firebase_modules():
    try:
        import firebase_admin
        from firebase_admin import auth as firebase_auth
        from firebase_admin import firestore as firebase_firestore
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Firebase Admin não está disponível no servidor.") from exc
    if not firebase_admin._apps:
        raise HTTPException(status_code=503, detail="Firebase Admin não está configurado no Render.")
    return firebase_admin, firebase_auth, firebase_firestore


def _verify_user(authorization: str | None) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Faça login no Resolvei para continuar.")
    _, firebase_auth, _ = _firebase_modules()
    try:
        return firebase_auth.verify_id_token(authorization[7:].strip())
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Sessão Firebase inválida ou expirada.") from exc


def _is_admin(user: dict[str, Any]) -> bool:
    # Configure one identity only. When a UID is present it takes priority,
    # so an accidentally populated email variable cannot grant a second account.
    if BLOG_ADMIN_UID:
        return user.get("uid") == BLOG_ADMIN_UID
    email = str(user.get("email") or "").strip().lower()
    return bool(
        BLOG_ADMIN_EMAIL
        and email == BLOG_ADMIN_EMAIL
        and user.get("email_verified") is True
    )


def _require_admin(authorization: str | None) -> dict[str, Any]:
    if not BLOG_ADMIN_UID and not BLOG_ADMIN_EMAIL:
        raise HTTPException(
            status_code=503,
            detail="O editor ainda não foi habilitado. Configure BLOG_ADMIN_EMAIL ou BLOG_ADMIN_UID nas variáveis de ambiente do Render.",
        )
    user = _verify_user(authorization)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="Acesso restrito à conta administradora do Blog Resolvei.")
    return user


def _db():
    _, _, firebase_firestore = _firebase_modules()
    return firebase_firestore.client()


def _timestamp_iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _serialize_post(snapshot) -> dict[str, Any]:
    data = snapshot.to_dict() or {}
    for field in ("createdAt", "updatedAt", "publishedAt"):
        data[field] = _timestamp_iso(data.get(field))
    data["slug"] = snapshot.id
    return data


def _normalize_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower())
    return slug.strip("-")[:120]


def _clean_html(value: str) -> str:
    clean = bleach.clean(
        value or "",
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
        protocols=ALLOWED_PROTOCOLS,
        strip=True,
        strip_comments=True,
    )
    return clean


def _validate_payload(req: BlogPostInput) -> dict[str, Any]:
    slug = _normalize_slug(req.slug)
    if len(slug) < 3:
        raise HTTPException(status_code=400, detail="O endereço do post precisa ter pelo menos 3 caracteres.")
    if req.status not in {"draft", "published"}:
        raise HTTPException(status_code=400, detail="Status de publicação inválido.")
    cover = req.cover_image.strip()
    if cover:
        parsed = urlparse(cover)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise HTTPException(status_code=400, detail="A imagem de capa deve usar um endereço HTTP ou HTTPS.")
    product_link = req.product_link.strip()
    if product_link:
        parsed = urlparse(product_link)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise HTTPException(status_code=400, detail="O link do produto deve usar um endereço HTTP ou HTTPS.")
    body = _clean_html(req.body_html)
    if not re.sub(r"<[^>]+>", "", body).strip():
        raise HTTPException(status_code=400, detail="Escreva o conteúdo do review antes de salvar.")
    score = req.technical_score
    verdict = ""
    if score is not None:
        verdict = (
            "Excelente" if score >= 9 else
            "Recomendado" if score >= 8 else
            "Bom com ressalvas" if score >= 7 else
            "Para um perfil específico" if score >= 6 else
            "Não recomendado"
        )
    tags = []
    for tag in req.tags[:20]:
        item = str(tag).strip()[:40]
        if item and item not in tags:
            tags.append(item)
    return {
        "title": req.title.strip(),
        "slug": slug,
        "category": req.category.strip() or "Outros produtos",
        "excerpt": req.excerpt.strip(),
        "coverImage": cover,
        "productLink": product_link,
        "bodyHtml": body,
        "tags": tags,
        "seoTitle": req.seo_title.strip(),
        "seoDescription": req.seo_description.strip(),
        "technicalScore": req.technical_score,
        "verdict": verdict,
        "scoreSummary": req.score_summary.strip(),
        "scoreConfidence": req.score_confidence.strip(),
        "scoreCriteria": req.score_criteria[:8],
        "highlights": req.highlights[:12],
        "limitations": req.limitations[:12],
        "specs": req.specs[:40],
        "sources": req.sources[:12],
        "productGallery": req.product_gallery[:8],
        "status": req.status,
    }



def _validate_public_url(value: str) -> str:
    parsed = urlparse(str(value or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Informe um link público HTTP ou HTTPS válido.")
    host = parsed.hostname.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise HTTPException(status_code=400, detail="O endereço informado não é um site público.")
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise ValueError("host não público")
    except Exception as exc:
        raise HTTPException(status_code=400, detail="O link precisa apontar para um domínio público acessível.") from exc
    return parsed.geturl()


def _fetch_public_page(value: str) -> dict[str, Any]:
    current = _validate_public_url(value)
    response = None
    for _ in range(4):
        _validate_public_url(current)
        try:
            response = requests.get(current, headers={"User-Agent": "Mozilla/5.0 (compatible; ResolveiReviewBot/1.0)", "Accept": "text/html,application/xhtml+xml"}, timeout=(8, 18), allow_redirects=False, stream=True)
        except requests.RequestException as exc:
            return {"url": current, "error": "Não foi possível acessar a página da oferta: " + str(exc)[:180]}
        if response.is_redirect or response.is_permanent_redirect:
            target = response.headers.get("Location")
            response.close()
            if not target:
                return {"url": current, "error": "A loja redirecionou sem informar o destino."}
            current = urljoin(current, target)
            continue
        break
    if response is None:
        return {"url": current, "error": "A página da oferta não respondeu."}
    try:
        if response.status_code >= 400:
            return {"url": current, "error": "A loja bloqueou ou não permitiu a leitura automática (HTTP " + str(response.status_code) + ")."}
        content_type = response.headers.get("Content-Type", "").lower()
        if "html" not in content_type and "xhtml" not in content_type:
            return {"url": current, "error": "O endereço não retornou uma página HTML de produto."}
        chunks, size = [], 0
        for chunk in response.iter_content(65536):
            if not chunk:
                continue
            size += len(chunk)
            if size > 2 * 1024 * 1024:
                return {"url": current, "error": "A página da oferta excede o limite de leitura automática."}
            chunks.append(chunk)
        return _extract_product_page(current, b"".join(chunks).decode(response.encoding or "utf-8", errors="replace"))
    finally:
        response.close()



def _extract_product_page(page_url: str, html_text: str) -> dict[str, Any]:
    soup = BeautifulSoup(html_text, "html.parser")

    def meta(*names: str) -> str:
        for name in names:
            node = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
            if node and node.get("content"):
                return str(node.get("content")).strip()
        return ""

    title = meta("og:title", "twitter:title") or (soup.title.get_text(" ", strip=True) if soup.title else "")
    description = meta("og:description", "description", "twitter:description")
    product_objects = []

    def visit_jsonld(node: Any):
        if isinstance(node, list):
            for item in node:
                visit_jsonld(item)
        elif isinstance(node, dict):
            types = node.get("@type", [])
            if isinstance(types, str):
                types = [types]
            if any(str(item).lower() == "product" for item in types):
                product_objects.append(node)
            if "@graph" in node:
                visit_jsonld(node["@graph"])

    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            visit_jsonld(json.loads(script.string or script.get_text() or "{}"))
        except Exception:
            continue
    product = product_objects[0] if product_objects else {}
    title = title or str(product.get("name") or "").strip()
    description = description or str(product.get("description") or "").strip()
    brand = product.get("brand") or {}
    if isinstance(brand, dict):
        brand = brand.get("name", "")

    specs = []
    for key in ("sku", "mpn", "gtin13", "model", "color", "weight", "category"):
        value = product.get(key)
        if value and not isinstance(value, (dict, list)):
            specs.append({"label": key.upper() if key in {"sku", "mpn"} else key.capitalize(), "value": str(value)[:220]})
    additional = product.get("additionalProperty") or []
    if isinstance(additional, dict):
        additional = [additional]
    if isinstance(additional, list):
        for item in additional[:30]:
            if isinstance(item, dict) and item.get("name") and item.get("value"):
                specs.append({"label": str(item["name"])[:100], "value": str(item["value"])[:220]})

    offers = product.get("offers") or {}
    if isinstance(offers, list):
        offers = offers[0] if offers else {}
    if isinstance(offers, dict):
        price = offers.get("price")
        price_spec = offers.get("priceSpecification") or {}
        if not price and isinstance(price_spec, dict):
            price = price_spec.get("price")
        if price:
            specs.append({"label": "Preço identificado na página", "value": str(price) + " " + str(offers.get("priceCurrency") or "BRL")})

    for row in soup.select("table tr, .product-specs li, .specification li, dl"):
        cells = row.find_all(["th", "td", "dt", "dd"], recursive=True)
        if len(cells) >= 2:
            label, value = cells[0].get_text(" ", strip=True), cells[1].get_text(" ", strip=True)
            if label and value and len(label) < 100 and len(value) < 260:
                specs.append({"label": label, "value": value})

    images = []
    for value in [meta("og:image", "twitter:image"), product.get("image")]:
        if isinstance(value, str) and value:
            images.append(urljoin(page_url, value))
        elif isinstance(value, list):
            images.extend(urljoin(page_url, str(item)) for item in value[:8] if isinstance(item, str))
        elif isinstance(value, dict):
            image_url = value.get("url") or value.get("contentUrl")
            if image_url:
                images.append(urljoin(page_url, str(image_url)))
    clean_soup = BeautifulSoup(str(soup), "html.parser")
    for node in clean_soup(["script", "style", "noscript", "svg", "footer", "nav", "header", "form"]):
        node.decompose()
    main = clean_soup.find("main") or clean_soup.find("article") or clean_soup.body or clean_soup
    page_text = " ".join(main.get_text(" ", strip=True).split())
    unique_images, unique_specs, seen_specs = [], [], set()
    for image_url in images:
        parsed = urlparse(image_url)
        if parsed.scheme in {"http", "https"} and parsed.netloc and image_url not in unique_images:
            unique_images.append(image_url)
    for item in specs:
        marker = (item["label"].lower(), item["value"].lower())
        if marker not in seen_specs:
            seen_specs.add(marker)
            unique_specs.append(item)
    return {
        "url": page_url,
        "title": title[:300],
        "description": description[:1800],
        "brand": str(brand)[:120],
        "product": product,
        "specs": unique_specs[:40],
        "images": unique_images[:8],
        "pageText": page_text[:14000],
    }



def _optional_product_research(query: str) -> list[dict[str, str]]:
    try:
        from server import SERPAPI_KEY
        if not SERPAPI_KEY or not query:
            return []
        response = requests.get(
            "https://serpapi.com/search.json",
            params={"engine": "google", "q": query + " ficha técnica especificações site oficial", "hl": "pt-br", "gl": "br", "api_key": SERPAPI_KEY},
            timeout=(5, 12),
        )
        response.raise_for_status()
        data = response.json()
        results = []
        for item in (data.get("organic_results") or [])[:6]:
            link = item.get("link")
            if not link:
                continue
            parsed = urlparse(link)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                continue
            results.append({
                "label": str(item.get("title") or parsed.netloc)[:140],
                "url": link[:2048],
                "snippet": str(item.get("snippet") or "")[:900],
            })
        return results
    except Exception as exc:
        logger.info("Pesquisa complementar do review indisponível: %s", exc)
        return []



def _optional_product_images(query: str) -> list[str]:
    try:
        from server import SERPAPI_KEY
        if not SERPAPI_KEY or not query:
            return []
        response = requests.get(
            "https://serpapi.com/search.json",
            params={"engine": "google_images", "q": query + " produto", "hl": "pt-br", "gl": "br", "api_key": SERPAPI_KEY},
            timeout=(5, 12),
        )
        response.raise_for_status()
        images = []
        for item in (response.json().get("images_results") or [])[:12]:
            image_url = item.get("original") or item.get("thumbnail")
            parsed = urlparse(str(image_url or ""))
            if parsed.scheme == "https" and parsed.netloc and image_url not in images:
                images.append(image_url)
            if len(images) >= 5:
                break
        return images
    except Exception as exc:
        logger.info("Pesquisa de imagens do produto indisponível: %s", exc)
        return []


def _parse_ai_json(value: str) -> dict[str, Any]:
    text = str(value or "").strip()
    fence = chr(96) * 3
    if text.startswith(fence):
        text = text[len(fence):].strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()
        if text.endswith(fence):
            text = text[:-len(fence)].strip()
    try:
        parsed = json.loads(text)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise HTTPException(status_code=502, detail="A IA não retornou o formato estruturado esperado. Tente novamente.")
        try:
            parsed = json.loads(text[start:end + 1])
        except Exception as exc:
            raise HTTPException(status_code=502, detail="A resposta da IA não pôde ser interpretada como JSON.") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=502, detail="A IA retornou uma estrutura de review inválida.")
    return parsed


def _call_review_ai(provider: str, api_key: str, model: str, prompt: str) -> str:
    if provider == "anthropic":
        model = model or "claude-3-5-haiku-latest"
        response = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": model, "max_tokens": 7000, "messages": [{"role": "user", "content": prompt}]},
            timeout=(10, 120),
        )
        response.raise_for_status()
        return "".join(item.get("text", "") for item in response.json().get("content", []))
    from server import _provider_call
    return _provider_call(provider, api_key, model, prompt)


def _build_review_prompt(page: dict[str, Any], research: list[dict[str, str]], notes: str) -> str:
    rubric = [
        {"name": "Desempenho", "weight": 30},
        {"name": "Construção e durabilidade", "weight": 20},
        {"name": "Recursos e tecnologia", "weight": 20},
        {"name": "Usabilidade e compatibilidade", "weight": 15},
        {"name": "Eficiência técnica", "weight": 15},
    ]
    context = {
        "pagina_da_oferta": page,
        "pesquisa_complementar": research,
        "informacoes_do_administrador": notes,
    }
    return (
        "Você é o analista técnico editorial do portal Resolvei, no Brasil. Produza um review completo, objetivo e útil sobre o produto identificado. "
        "Responda SOMENTE com um objeto JSON válido, sem markdown ou texto antes/depois. "
        "Não invente especificações, medições, testes presenciais, certificações, preços atuais ou recursos. "
        "Use apenas fatos presentes no material recebido. Quando um dado estiver ausente ou não puder ser confirmado, declare isso no texto e não o preencha por suposição. "
        "Não diga que o Resolvei testou fisicamente o produto. Diferencie claramente dados do fabricante/loja de inferências editoriais. "
        "O score é editorial e técnico, jamais calculado por opinião, curtidas ou comentários de leitores. Não permita que preço promocional, comissão, marca famosa ou popularidade aumentem a nota. "
        "Avalie os 5 critérios abaixo com nota de 0 a 10 e explique cada nota com evidências. Se não houver evidência suficiente para um critério, devolva score null e explique a lacuna. "
        "Pesos fixos que serão aplicados pelo servidor: " + json.dumps(rubric, ensure_ascii=False) + ". "
        "O servidor calculará a média ponderada apenas dos critérios avaliáveis; se houver menos de 3 critérios com evidência suficiente, o score geral ficará indisponível. "
        "Escolha category somente entre Celulares, Informática, Áudio e vídeo, Eletrodomésticos, Casa inteligente, Games, Outros produtos e Guias de compra. "
        "Retorne as chaves: title, category, excerpt, verdict, scoreSummary, scoreConfidence (Alta, Média ou Baixa), scoreCriteria (array com name, score, summary), highlights (array de strings), limitations (array de strings), specs (array com label, value, comment opcional), bodyHtml (HTML simples com h2, h3, p, ul, li, strong), tags (array), seoTitle, seoDescription. "
        "O bodyHtml deve ter estrutura editorial clara: resumo, design/construção, desempenho quando houver dados, recursos, experiência de uso, concorrentes apenas se comparáveis nos dados, para quem faz sentido, limitações e conclusão. "
        "Escreva em português brasileiro, sem tom publicitário e sem chamadas de compra. "
        "Contexto de evidências:\n" + json.dumps(context, ensure_ascii=False)[:26000]
    )




@router.post("/generate-review")
def blog_generate_review(req: ReviewGenerateInput, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _require_admin(authorization)
    product_url = _validate_public_url(req.product_link)
    page = _fetch_public_page(product_url)
    if page.get("error"):
        page.update({"title": "", "description": "", "brand": "", "product": {}, "specs": [], "images": [], "pageText": ""})
    query = " ".join(part for part in [page.get("brand", ""), page.get("title", ""), req.notes[:240], "ficha técnica"] if part).strip()
    research = _optional_product_research(query)
    if not page.get("images") and query.strip() != "ficha técnica":
        page["images"] = _optional_product_images(query)
    from server import _resolve_ai_credentials
    provider, api_key, model = _resolve_ai_credentials(authorization, "")
    prompt = _build_review_prompt(page, research, req.notes)
    try:
        raw = _call_review_ai(provider, api_key, model, prompt)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Falha na geração do review técnico.")
        raise HTTPException(status_code=502, detail="A IA não conseguiu gerar o review: " + str(exc)[:260]) from exc
    generated = _parse_ai_json(raw)
    criteria_weights = {
        "desempenho": 30,
        "construção e durabilidade": 20,
        "recursos e tecnologia": 20,
        "usabilidade e compatibilidade": 15,
        "eficiência técnica": 15,
    }
    criteria = []
    seen_criteria = set()
    raw_criteria = generated.get("scoreCriteria")
    weighted_total, weight_total = 0.0, 0
    for item in (raw_criteria[:8] if isinstance(raw_criteria, list) else []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:90]
        try:
            score = float(item.get("score"))
        except (TypeError, ValueError):
            continue
        if not name or not 0 <= score <= 10:
            continue
        key = name.casefold()
        weight = criteria_weights.get(key, 0)
        if not weight or key in seen_criteria:
            continue
        seen_criteria.add(key)
        summary = str(item.get("summary") or "")[:420]
        criteria.append({"name": name, "score": round(score, 1), "weight": weight, "summary": summary})
        weighted_total += score * weight
        weight_total += weight
    technical_score = round(weighted_total / weight_total, 1) if len(criteria) >= 3 else None
    verdict = ""
    if technical_score is not None:
        verdict = (
            "Excelente" if technical_score >= 9 else
            "Recomendado" if technical_score >= 8 else
            "Bom com ressalvas" if technical_score >= 7 else
            "Para um perfil específico" if technical_score >= 6 else
            "Não recomendado"
        )
    title = str(generated.get("title") or page.get("title") or "Review técnico de produto").strip()[:140]
    category = str(generated.get("category") or "Outros produtos").strip()[:60]
    allowed_categories = {"Celulares", "Informática", "Áudio e vídeo", "Eletrodomésticos", "Casa inteligente", "Games", "Outros produtos", "Guias de compra"}
    if category not in allowed_categories:
        category = "Outros produtos"
    excerpt = str(generated.get("excerpt") or "")[:320]
    body = _clean_html(str(generated.get("bodyHtml") or ""))
    if not re.sub(r"<[^>]+>", "", body).strip():
        raise HTTPException(status_code=502, detail="A IA não produziu o texto completo do review. Tente novamente.")
    sources = [{"label": "Página da oferta / produto", "url": page.get("url") or product_url}]
    for item in research:
        if item.get("url") and item["url"] != product_url:
            sources.append({"label": item.get("label") or "Pesquisa complementar", "url": item["url"]})
    confidence = "Alta" if technical_score is not None and len(criteria) == 5 and len(research) >= 2 and not page.get("error") else "Média" if technical_score is not None and len(criteria) >= 4 and not page.get("error") else "Baixa"
    score_summary = str(generated.get("scoreSummary") or "")[:1600]
    if technical_score is None:
        score_summary = "Ainda não há evidências técnicas verificáveis suficientes para atribuir uma nota geral. Complete os dados do produto antes de publicar uma avaliação pontuada."
    raw_tags = generated.get("tags")
    raw_highlights = generated.get("highlights")
    raw_limitations = generated.get("limitations")
    raw_specs = generated.get("specs")
    images = page.get("images") or []
    return {
        "ok": True,
        "notice": "Review gerado como rascunho. Revise os dados e as fontes antes de publicar." + (" A loja limitou a leitura automática; confirme os dados com informações adicionais antes de publicar." if page.get("error") else "") + (" Não foi localizada uma imagem automática; envie uma imagem de capa antes de publicar." if not images else ""),
        "post": {
            "title": title,
            "slug": _normalize_slug(str(generated.get("slug") or title)),
            "category": category,
            "excerpt": excerpt,
            "coverImage": images[0] if images else "",
            "productLink": product_url,
            "bodyHtml": body,
            "tags": [str(item)[:40] for item in (raw_tags[:20] if isinstance(raw_tags, list) else []) if str(item).strip()],
            "seoTitle": str(generated.get("seoTitle") or title)[:160],
            "seoDescription": str(generated.get("seoDescription") or excerpt)[:240],
            "technicalScore": technical_score,
            "verdict": verdict,
            "scoreSummary": score_summary,
            "scoreConfidence": confidence,
            "scoreCriteria": criteria,
            "highlights": [str(item)[:420] for item in (raw_highlights[:12] if isinstance(raw_highlights, list) else []) if str(item).strip()],
            "limitations": [str(item)[:420] for item in (raw_limitations[:12] if isinstance(raw_limitations, list) else []) if str(item).strip()],
            "specs": raw_specs[:40] if isinstance(raw_specs, list) else [],
            "sources": sources[:8],
            "productGallery": images[1:6],
            "status": "draft",
        },
    }


def _serialize_comment(snapshot) -> dict[str, Any]:
    data = snapshot.to_dict() or {}
    return {
        "id": snapshot.id,
        "author": str(data.get("author") or "Leitor Resolvei")[:60],
        "body": str(data.get("body") or ""),
        "createdAt": _timestamp_iso(data.get("createdAt")),
    }


@router.get("/posts/{slug}/comments")
def blog_public_comments(slug: str) -> dict[str, Any]:
    try:
        post_ref = _db().collection("blogPosts").document(slug)
        post = post_ref.get()
        post_data = post.to_dict() or {}
        if not post.exists or post_data.get("status") != "published":
            raise HTTPException(status_code=404, detail="Review não encontrado.")
        docs = post_ref.collection("comments").where("status", "==", "published").stream()
        comments = [_serialize_comment(doc) for doc in docs]
        comments.sort(key=lambda item: item.get("createdAt") or "", reverse=True)
        return {"comments": comments[:50], "commentCount": int(post_data.get("commentCount") or len(comments))}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Não foi possível carregar os comentários.") from exc


@router.post("/posts/{slug}/comments")
def blog_create_comment(slug: str, req: ReviewCommentInput, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    user = _verify_user(authorization)
    body = re.sub(r"\s+", " ", req.body).strip()
    if not body:
        raise HTTPException(status_code=400, detail="Escreva um comentário antes de publicar.")
    post_ref = _db().collection("blogPosts").document(slug)
    post = post_ref.get()
    if not post.exists or (post.to_dict() or {}).get("status") != "published":
        raise HTTPException(status_code=404, detail="Review não encontrado.")
    _, _, firebase_firestore = _firebase_modules()
    author = str(user.get("name") or user.get("display_name") or "Leitor Resolvei").strip()[:60]
    ref = post_ref.collection("comments").document()
    ref.set({
        "author": author,
        "body": body,
        "uid": str(user.get("uid") or ""),
        "status": "published",
        "createdAt": firebase_firestore.SERVER_TIMESTAMP,
    })
    post_ref.update({"commentCount": firebase_firestore.Increment(1)})
    return {"ok": True, "comment": _serialize_comment(ref.get())}


@router.get("/admin-status")
def blog_admin_status(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    configured = bool(BLOG_ADMIN_UID or BLOG_ADMIN_EMAIL)
    if not authorization:
        return {"configured": configured, "isAdmin": False}
    try:
        user = _verify_user(authorization)
    except HTTPException:
        return {"configured": configured, "isAdmin": False}
    return {"configured": configured, "isAdmin": _is_admin(user)}


@router.get("/posts")
def blog_public_posts() -> dict[str, Any]:
    if not BLOG_ADMIN_UID and not BLOG_ADMIN_EMAIL:
        # Public article reading remains enabled only after the blog's admin
        # account has been configured, preventing an unowned editorial space.
        return {"posts": []}
    try:
        docs = _db().collection("blogPosts").where("status", "==", "published").stream()
        posts = [_serialize_post(doc) for doc in docs]
        posts.sort(key=lambda post: post.get("publishedAt") or post.get("createdAt") or "", reverse=True)
        return {"posts": posts[:60]}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Não foi possível acessar as publicações do blog no Firestore.") from exc


@router.get("/posts/{slug}")
def blog_public_post(slug: str) -> dict[str, Any]:
    if not BLOG_ADMIN_UID and not BLOG_ADMIN_EMAIL:
        raise HTTPException(status_code=404, detail="Review não encontrado.")
    try:
        snapshot = _db().collection("blogPosts").document(slug).get()
        if not snapshot.exists:
            raise HTTPException(status_code=404, detail="Review não encontrado.")
        post = _serialize_post(snapshot)
        if post.get("status") != "published":
            raise HTTPException(status_code=404, detail="Review não encontrado.")
        _, _, firebase_firestore = _firebase_modules()
        snapshot.reference.update({"viewCount": firebase_firestore.Increment(1)})
        post["viewCount"] = int(post.get("viewCount") or 0) + 1
        return {"post": post}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Não foi possível carregar este review.") from exc


@router.get("/admin/posts")
def blog_admin_posts(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _require_admin(authorization)
    try:
        docs = _db().collection("blogPosts").stream()
        posts = [_serialize_post(doc) for doc in docs]
        posts.sort(key=lambda post: post.get("updatedAt") or post.get("createdAt") or "", reverse=True)
        return {"posts": posts}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Não foi possível carregar os posts no Firestore.") from exc


@router.post("/posts")
def blog_create_post(req: BlogPostInput, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _require_admin(authorization)
    data = _validate_payload(req)
    _, _, firebase_firestore = _firebase_modules()
    ref = firebase_firestore.client().collection("blogPosts").document(data["slug"])
    if ref.get().exists:
        raise HTTPException(status_code=409, detail="Já existe um post com esse endereço. Escolha outro slug.")
    now = firebase_firestore.SERVER_TIMESTAMP
    data.update({
        "createdAt": now,
        "updatedAt": now,
        "publishedAt": now if data["status"] == "published" else None,
    })
    ref.set(data)
    saved = ref.get()
    return {"ok": True, "post": _serialize_post(saved)}


@router.put("/posts/{slug}")
def blog_update_post(slug: str, req: BlogPostInput, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _require_admin(authorization)
    data = _validate_payload(req)
    _, _, firebase_firestore = _firebase_modules()
    collection = firebase_firestore.client().collection("blogPosts")
    old_ref = collection.document(slug)
    old_snapshot = old_ref.get()
    if not old_snapshot.exists:
        raise HTTPException(status_code=404, detail="Post não encontrado.")
    old_data = old_snapshot.to_dict() or {}
    new_ref = collection.document(data["slug"])
    if data["slug"] != slug and new_ref.get().exists:
        raise HTTPException(status_code=409, detail="Já existe outro post com esse endereço.")
    now = firebase_firestore.SERVER_TIMESTAMP
    was_published = old_data.get("status") == "published"
    data["createdAt"] = old_data.get("createdAt") or now
    data["updatedAt"] = now
    if data["status"] == "published":
        data["publishedAt"] = old_data.get("publishedAt") if was_published else now
    else:
        data["publishedAt"] = None
    new_ref.set(data)
    if data["slug"] != slug:
        old_ref.delete()
    return {"ok": True, "post": _serialize_post(new_ref.get())}


@router.delete("/posts/{slug}")
def blog_delete_post(slug: str, authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _require_admin(authorization)
    ref = _db().collection("blogPosts").document(slug)
    snapshot = ref.get()
    if not snapshot.exists:
        raise HTTPException(status_code=404, detail="Post não encontrado.")
    ref.delete()
    return {"ok": True, "deleted": True}


@router.post("/upload")
async def blog_upload_image(
    file: UploadFile = File(...),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_admin(authorization)
    content_type = (file.content_type or "").lower()
    extension = IMAGE_TYPES.get(content_type)
    if not extension:
        raise HTTPException(status_code=415, detail="Formato de imagem não suportado. Use JPG, PNG, WEBP ou GIF.")
    contents = await file.read(MAX_IMAGE_BYTES + 1)
    if len(contents) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="A imagem deve ter no máximo 8 MB.")
    if not contents:
        raise HTTPException(status_code=400, detail="O arquivo de imagem está vazio.")
    if not FIREBASE_STORAGE_BUCKET:
        raise HTTPException(status_code=503, detail="Configure FIREBASE_STORAGE_BUCKET nas variáveis do Render.")
    try:
        import firebase_admin
        from firebase_admin import storage as firebase_storage
        if not firebase_admin._apps:
            raise RuntimeError("Firebase Admin não está inicializado.")
        bucket = firebase_storage.bucket(FIREBASE_STORAGE_BUCKET)
        object_name = f"blog/{uuid.uuid4().hex}.{extension}"
        token = uuid.uuid4().hex
        blob = bucket.blob(object_name)
        blob.cache_control = "public, max-age=31536000, immutable"
        blob.metadata = {"firebaseStorageDownloadTokens": token}
        blob.upload_from_string(contents, content_type=content_type, if_generation_match=0)
        encoded_name = quote(object_name, safe="")
        url = f"https://firebasestorage.googleapis.com/v0/b/{bucket.name}/o/{encoded_name}?alt=media&token={token}"
        return {"ok": True, "url": url, "path": object_name}
    except HTTPException:
        raise
    except Exception as exc:
        error_code = getattr(exc, "code", None)
        response = getattr(exc, "response", None)
        if not isinstance(error_code, int) and response is not None:
            error_code = getattr(response, "status_code", None)
        error_text = str(exc).lower()
        logger.exception(
            "Falha no upload do Blog Resolvei para o bucket %s (HTTP %s)",
            FIREBASE_STORAGE_BUCKET or "<não configurado>",
            error_code or "desconhecido",
        )
        if error_code == 402 or "billing account" in error_text or "spark pricing plan" in error_text:
            detail = (
                "O Firebase recusou o Storage por cobrança/plano. O Cloud Storage for Firebase "
                "exige o plano Blaze; confira também se a conta de faturamento está ativa."
            )
        elif error_code == 404 or "bucket" in error_text and ("not found" in error_text or "does not exist" in error_text):
            detail = (
                "O bucket informado não foi encontrado. Confira em Firebase Console → Storage → Files "
                "o nome exato do bucket e compare com FIREBASE_STORAGE_BUCKET no Render."
            )
        elif error_code == 403:
            detail = (
                "O Firebase/Google Cloud recusou a permissão (HTTP 403). Confira se o projeto está no plano "
                "Blaze com faturamento ativo e se a conta de serviço do Render tem permissão "
                "storage.objects.create no bucket. O log do Render contém o motivo técnico retornado pelo Google."
            )
        else:
            detail = (
                "Falha no Firebase Storage"
                + (f" (HTTP {error_code})" if error_code else f" ({type(exc).__name__})")
                + ". Consulte os logs do serviço Resolvei no Render para ver o motivo técnico."
            )
        raise HTTPException(status_code=503, detail=detail) from exc
