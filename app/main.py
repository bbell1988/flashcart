import hashlib
import json

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import text, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.models import User, Product, Order, OrderItem, IdempotencyKey, Outbox
from app.schemas import (
    UserCreate,
    UserOut,
    ProductCreate,
    ProductOut,
    OrderCreate,
    OrderOut,
    LoginRequest,
    Token,
    RoleUpdate
)

from pydantic import BaseModel

from app.security import (
    get_current_user,
    hash_password,
    verify_password,
    create_access_token,
    require_role
)

app = FastAPI()

@app.get('/health')
def get_health():
    return {'status': 'ok'}

class DbCheckOut(BaseModel):
    result: int

@app.get('/dbcheck', response_model=DbCheckOut)
async def get_dbcheck(db: AsyncSession = Depends(get_db)):
    result = await db.execute(text('SELECT 1'))
    return DbCheckOut(result=result.scalar_one())

@app.get('/products', response_model=list[ProductOut])
async def get_products(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Product))        
    return result.scalars().all()

@app.get('/products/{id}', response_model=ProductOut)
async def get_product_by_id(id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Product).where(Product.id == id))
    product = result.scalar_one_or_none()
    if product is None:
        raise HTTPException(status_code=404,detail=f'No product exists with id {id}')
    else:
        return product

@app.post('/products', response_model=ProductOut)
async def post_products(
    product_in: ProductCreate,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_role('admin'))):
    new_product = Product(**product_in.model_dump())
    db.add(new_product)
    await db.commit()
    await db.refresh(new_product)
    return new_product

@app.post('/register', response_model=UserOut)
async def register_user(user_in: UserCreate, db: AsyncSession = Depends(get_db)):

    hashed_password = hash_password(user_in.password)
    new_user = User(name=user_in.name, email=user_in.email, password_hash=hashed_password)
    try:
        db.add(new_user)
        await db.commit()
        await db.refresh(new_user)
        return new_user    
    except IntegrityError as e:
        await db.rollback()
        if 'ix_users_email' in str(e.orig):
            raise HTTPException(status_code=409, detail="email already registered")
        raise

@app.post('/auth/login', response_model=Token)
async def login_user(login_in: LoginRequest, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(User).where(User.email==login_in.email))
    user = result.scalar_one_or_none()

    if user is None or not verify_password(login_in.password, user.password_hash):
        raise HTTPException(status_code=401,detail='Invalid email or password')
    else:
        access_token = create_access_token({'sub': str(user.id)})
        return Token(access_token=access_token)

@app.get('/me', response_model=UserOut)
async def get_me(current_user: User = Depends(get_current_user)):
    return current_user

@app.patch('/users/{id}/role', response_model=UserOut)
async def update_user_role(
    id: int,
    role_in: RoleUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role('admin')),
):
    result = await db.execute(select(User).where(User.id == id))
    user = result.scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail=f'No user exists with id {id}')

    if user.id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot change your own role")

    user.role = role_in.role
    await db.commit()
    await db.refresh(user)
    return user

@app.post('/orders', response_model=OrderOut)
async def place_order(
    order_in: OrderCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key header is required")

    request_hash = hashlib.sha256(order_in.model_dump_json().encode()).hexdigest()

    existing_result = await db.execute(
        select(IdempotencyKey).where(
            IdempotencyKey.user_id == current_user.id,
            IdempotencyKey.key == idempotency_key,
        )
    )
    existing_key = existing_result.scalar_one_or_none()

    if existing_key is not None:
        if existing_key.request_hash != request_hash:
            raise HTTPException(
                status_code=409,
                detail="Idempotency-Key was already used with a different request body",
            )
        return JSONResponse(
            status_code=existing_key.response_status,
            content=json.loads(existing_key.response_body),
        )

    products: dict[int, Product] = {}

    for item in order_in.items:
        result = await db.execute(select(Product).where(Product.id == item.product_id))
        product = result.scalar_one_or_none()

        if product is None:
            raise HTTPException(status_code=404, detail=f'No product exists with id {item.product_id}')
        if product.stock_qty < item.quantity:
            raise HTTPException(status_code=400, detail=f'Insufficient stock for product {item.product_id}')

        products[item.product_id] = product

    new_order = Order(user_id=current_user.id)
    db.add(new_order)
    await db.flush()

    MAX_RETRIES = 3

    for item in order_in.items:
        product = products[item.product_id]

        for attempt in range(MAX_RETRIES):
            result = await db.execute(
                update(Product)
                .where(Product.id == item.product_id, Product.version == product.version)
                .values(stock_qty=Product.stock_qty - item.quantity, version=Product.version + 1)
                .returning(Product.id)
            )
            if result.scalar_one_or_none() is not None:
                break

            refreshed = await db.execute(select(Product).where(Product.id == item.product_id))
            product = refreshed.scalar_one()
            if product.stock_qty < item.quantity:
                raise HTTPException(
                    status_code=400,
                    detail=f'Insufficient stock for product {item.product_id}',
                )
        else: # executes only if for loop completes without break
            raise HTTPException(
                status_code=409,
                detail=f'Conflict updating stock for product {item.product_id}; please retry',
            )

        order_item = OrderItem(
            order_id=new_order.id,
            product_id=item.product_id,
            quantity=item.quantity,
            price_at_purchase=product.price_cents,
        )
        db.add(order_item)

    await db.flush()
    await db.refresh(new_order, attribute_names=["items"])

    order_out = OrderOut.model_validate(new_order)
    db.add(
        IdempotencyKey(
            user_id=current_user.id,
            key=idempotency_key,
            request_hash=request_hash,
            response_status=200,
            response_body=order_out.model_dump_json(),
        )
    )
    db.add(
        Outbox(
            aggregate_type="order",
            aggregate_id=new_order.id,
            event_type="order.created",
            payload=json.dumps({"order_id": new_order.id}),
        )
    )
    await db.commit()

    return new_order

@app.get('/orders', response_model=list[OrderOut])
async def get_orders(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    query = select(Order).options(selectinload(Order.items))
    if current_user.role == 'admin':
        result = await db.execute(query)
    else:
        result = await db.execute(query.where(Order.user_id == current_user.id))
    return result.scalars().all()

@app.get('/orders/{id}', response_model= OrderOut)
async def get_order_by_id(
    id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Order).where(Order.id == id).options(selectinload(Order.items))
    )
    order = result.scalar_one_or_none()

    if order is None or (
        current_user.role != 'admin' and (current_user.id != order.user_id)):
            # decided to use 404 error instead of 403 as extra security measure
            raise HTTPException(status_code=404, detail='No order found')

    return order