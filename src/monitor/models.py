from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime


@dataclass
class RouteQuery:
    """Uma rota a monitorar. Vem da tabela `routes` (ou do routes.yaml no seed)."""

    name: str
    origin: str
    dest: str
    depart_range: tuple[date, date]
    adults: int = 1
    return_after_days: tuple[int, int] | None = None
    target_price: float | None = None
    drop_pct: float | None = None
    nonstop: bool = False
    currency: str = "BRL"
    id: int | None = None
    active: bool = True
    hubs: list[str] = field(default_factory=list)  # vazio = estratégia de hub desligada (ADR-009)
    # Multidestino (ADR-010): chega em `dest` e volta saindo de `return_from`,
    # cotado como 2 bilhetes só de ida. None = ida e volta normal.
    return_from: str | None = None
    # "Volta até": data máxima de volta. Com ela, cada ida testa a viagem mais
    # longa da faixa de noites que ainda volta até essa data (dates.trip_for).
    return_by: date | None = None

    @property
    def key(self) -> str:
        """Identificador estável da rota (usado no histórico e no dedupe).

        Com id no banco a chave é `r<id>`, então editar alvo/nome/datas preserva
        o histórico. Sem id (rota só do YAML / testes) cai na string derivada.
        """
        if self.id is not None:
            return f"r{self.id}"
        rt = "ow" if self.return_after_days is None else f"{self.return_after_days[0]}-{self.return_after_days[1]}"
        return f"{self.origin}-{self.dest}-{rt}-{self.adults}p"


@dataclass(frozen=True)
class FlightSegment:
    origin: str
    dest: str
    departure_local: datetime
    arrival_local: datetime
    duration_minutes: int
    aircraft: str | None = None


@dataclass
class FlightLeg:
    """Itinerário detalhado de um trecho (voo + conexões).

    `airports` tem N+1 aeroportos para N segmentos: `["GRU","LHR","IST"]` para
    2 segmentos. `layover_minutes` tem N-1 valores (tempo de conexão entre
    segmentos consecutivos). `total_minutes` é porta-a-porta (inclui conexão).
    """

    airports: list[str]
    seg_minutes: list[int]
    layover_minutes: list[int]
    total_minutes: int
    segments: list[FlightSegment] = field(default_factory=list)

    @property
    def stops(self) -> int:
        return max(len(self.airports) - 2, 0)


@dataclass
class Offer:
    """Uma oferta de passagem concreta retornada por uma fonte."""

    route_key: str
    price: float
    currency: str
    depart_date: date
    return_date: date | None
    carrier: str
    stops: int
    deep_link: str | None = None
    raw: dict = field(default_factory=dict)
    outbound: FlightLeg | None = None  # detalhe do trecho de ida, quando a fonte fornece
    # Oferta via hub (ADR-009): `price` é a soma dos bilhetes em `legs`
    # (origem⇄hub, hub⇄destino); `via` é o código do hub.
    via: str | None = None
    legs: list["Offer"] = field(default_factory=list)
    # Origem/destino deste bilhete. Opcional: numa oferta direta vale o da
    # rota; num bilhete dentro de `legs` é o trecho em si (ex. GRU→LIS).
    origin: str | None = None
    dest: str | None = None
