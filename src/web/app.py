from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware

from src.web.api import (
    stocks,
    agents,
    settings,
    logs,
    providers,
    channels,
    datasources,
    accounts,
    history,
    news,
    market,
    auth,
    suggestions,
    quotes,
    klines,
    templates,
    feedback,
    discovery,
    price_alerts,
    context,
    recommendations,
    dashboard,
    paper_trading,
    chat,
    breakout,
    market_events,
    market_feed,
    market_mood,
    screener,
    strategy_analysis,
    system,
    tasks,
    backtests,
    t_monitor,
    auction_plan,
    trades,
    review,
)
from src.web.api import insights
from src.web.api.auth import get_current_user
from src.web.api.settings import get_app_version
from src.web.response import ResponseWrapperMiddleware


@asynccontextmanager
async def app_lifespan(app: FastAPI):
    """Delegate to the canonical server lifespan for direct uvicorn imports."""

    from server import lifespan as server_lifespan

    async with server_lifespan(app):
        yield


app = FastAPI(
    title="PanWatch API",
    version="0.1.0",
    lifespan=app_lifespan,
    redirect_slashes=False,  # 避免重定向丢失 Authorization header
)

app.add_middleware(ResponseWrapperMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 认证路由（无需登录）
app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
# 市场指数（公共数据，无需登录）
app.include_router(market.router, prefix="/api/market", tags=["market"])

# 需要登录的路由
protected = [Depends(get_current_user)]
app.include_router(
    stocks.router, prefix="/api/stocks", tags=["stocks"], dependencies=protected
)
app.include_router(
    quotes.router, prefix="/api/quotes", tags=["quotes"], dependencies=protected
)
app.include_router(
    klines.router, prefix="/api/klines", tags=["klines"], dependencies=protected
)
app.include_router(
    insights.router, prefix="/api/insights", tags=["insights"], dependencies=protected
)
app.include_router(
    accounts.router, prefix="/api", tags=["accounts"], dependencies=protected
)
app.include_router(
    agents.router, prefix="/api/agents", tags=["agents"], dependencies=protected
)
app.include_router(
    providers.router,
    prefix="/api/providers",
    tags=["providers"],
    dependencies=protected,
)
app.include_router(
    channels.router, prefix="/api/channels", tags=["channels"], dependencies=protected
)
app.include_router(
    datasources.router,
    prefix="/api/datasources",
    tags=["datasources"],
    dependencies=protected,
)
app.include_router(
    settings.router, prefix="/api/settings", tags=["settings"], dependencies=protected
)
app.include_router(
    logs.router, prefix="/api/logs", tags=["logs"], dependencies=protected
)
app.include_router(
    history.router, prefix="/api", tags=["history"], dependencies=protected
)
app.include_router(
    context.router, prefix="/api", tags=["context"], dependencies=protected
)
app.include_router(
    news.router, prefix="/api/news", tags=["news"], dependencies=protected
)
app.include_router(
    suggestions.router,
    prefix="/api/suggestions",
    tags=["suggestions"],
    dependencies=protected,
)
app.include_router(
    templates.router,
    prefix="/api/templates",
    tags=["templates"],
    dependencies=protected,
)
app.include_router(
    feedback.router,
    prefix="/api/feedback",
    tags=["feedback"],
    dependencies=protected,
)

app.include_router(
    discovery.router,
    prefix="/api/discovery",
    tags=["discovery"],
    dependencies=protected,
)
app.include_router(
    price_alerts.router,
    prefix="/api/price-alerts",
    tags=["price-alerts"],
    dependencies=protected,
)
app.include_router(
    recommendations.router,
    prefix="/api/recommendations",
    tags=["recommendations"],
    dependencies=protected,
)
app.include_router(
    dashboard.router,
    prefix="/api/dashboard",
    tags=["dashboard"],
    dependencies=protected,
)
app.include_router(
    paper_trading.router,
    prefix="/api/paper-trading",
    tags=["paper-trading"],
    dependencies=protected,
)
app.include_router(
    chat.router,
    prefix="/api/chat",
    tags=["chat"],
    dependencies=protected,
)
app.include_router(
    market_events.router,
    prefix="/api/market-events",
    tags=["market-events"],
    dependencies=protected,
)
app.include_router(
    market_feed.router,
    prefix="/api/market-feed",
    tags=["market-feed"],
    dependencies=protected,
)
app.include_router(
    screener.router,
    prefix="/api/screener",
    tags=["screener"],
    dependencies=protected,
)
app.include_router(
    strategy_analysis.router,
    prefix="/api/strategy-analysis",
    tags=["strategy-analysis"],
    dependencies=protected,
)
app.include_router(
    backtests.router,
    prefix="/api/backtests",
    tags=["backtests"],
    dependencies=protected,
)
app.include_router(
    t_monitor.router,
    prefix="/api/t-monitor",
    tags=["t-monitor"],
    dependencies=protected,
)
app.include_router(
    auction_plan.router,
    prefix="/api/auction-plan",
    tags=["auction-plan"],
    dependencies=protected,
)
app.include_router(
    market_mood.router,
    prefix="/api/market-mood",
    tags=["market-mood"],
    dependencies=protected,
)
app.include_router(
    breakout.router,
    prefix="/api/breakout",
    tags=["breakout"],
    dependencies=protected,
)
app.include_router(
    tasks.router,
    prefix="/api/tasks",
    tags=["tasks"],
    dependencies=protected,
)
app.include_router(
    system.router,
    prefix="/api/system",
    tags=["system"],
    dependencies=protected,
)
app.include_router(
    trades.router,
    prefix="/api/trades",
    tags=["trades"],
    dependencies=protected,
)
app.include_router(
    review.router,
    prefix="/api/review",
    tags=["review"],
    dependencies=protected,
)


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.get("/api/version")
async def version():
    """获取应用版本号（公开接口）"""
    return {"version": get_app_version()}
