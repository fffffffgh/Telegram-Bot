import httpx
from core.provider import SourceProvider
from core.models import QueryType, Result, ProviderMeta

class DeHashedProvider(SourceProvider):
    SUPPORTED = {QueryType.EMAIL, QueryType.PHONE, QueryType.USERNAME, QueryType.IP, QueryType.ADDRESS}

    def __init__(self, email: str | None, api_key: str | None):
        self.email = email
        self.api_key = api_key

    def meta(self) -> ProviderMeta:
        return ProviderMeta(
            name="DeHashed",
            query_types=list(self.SUPPORTED),
            is_paid=True,
            description="Платная мировая база утечек и credentials"
        )

    def supports(self, query_type: QueryType) -> bool:
        return query_type in self.SUPPORTED

    async def search(self, query_type: QueryType, query_value: str) -> list[Result]:
        if not self.api_key or not self.email:
            return [] # Пропускаем, если ключ не задан

        results = []
        headers = {"Accept": "application/json"}
        auth = (self.email, self.api_key)
        
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"https://api.dehashed.com/search?query={query_type.value}:{query_value}",
                auth=auth,
                headers=headers,
                timeout=15.0
            )
            if resp.status_code == 200:
                entries = resp.json().get("entries", []) or []
                for entry in entries:
                    results.append(Result(
                        source_name="DeHashed",
                        query_type=query_type,
                        query_value=query_value,
                        field="Скомпрометированный аккаунт",
                        value=f"{entry.get('email', '')} | Пароль/Хэш: {entry.get('password') or entry.get('hashed_password')}",
                        confidence=0.95,
                        raw=entry
                    ))
        return results