"""
DHAN WEBSOCKET CLIENT
Real-time market feed for LTP, Option Chain updates, and Market Depth

WebSocket URL: wss://api-feed.dhan.co?version=2
Protocol: Dhan Feed API v2
"""

import json
import asyncio
import websockets
from typing import Dict, List, Callable, Optional
from dataclasses import dataclass
from datetime import datetime
from loguru import logger
from enum import Enum


class InstrumentType(Enum):
    """Dhan instrument types for WebSocket"""
    INDEX = 0
    EQUITY = 1
    FUTIDX = 2
    FUTSTK = 3
    OPTIDX = 4
    OPTSTK = 5


class ExchangeSegment(Enum):
    """Exchange segments - Dhan API v2 (matches dhanhq library)"""
    IDX_I = 0       # Index segment
    NSE_EQ = 1      # NSE Cash
    NSE_FNO = 2     # NSE F&O
    NSE_CURRENCY = 3
    BSE_EQ = 4      # BSE Cash
    MCX_COMM = 5    # MCX Commodity
    BSE_CURRENCY = 7
    BSE_FNO = 8


@dataclass
class TickData:
    """Real-time tick data"""
    security_id: str
    exchange_segment: int
    ltp: float
    ltt: Optional[datetime]  # Last traded time
    ltq: Optional[int]  # Last traded quantity
    volume: Optional[int]
    bid: Optional[float]
    ask: Optional[float]
    oi: Optional[int]  # Open Interest
    oi_change: Optional[int]
    timestamp: datetime


@dataclass
class MarketDepth:
    """20-level market depth"""
    security_id: str
    exchange_segment: int
    bids: List[Dict[str, float]]  # [{'price': x, 'qty': y, 'orders': z}, ...]
    asks: List[Dict[str, float]]
    timestamp: datetime


class DhanWebSocket:
    """
    Dhan WebSocket client for real-time market data
    
    Subscription Types:
    - Ticker: Basic LTP, Volume, OI
    - Quote: LTP + Best Bid/Ask + OHLC
    - Depth: 20-level market depth
    """
    
    def __init__(self, access_token: str, client_id: str):
        """
        Args:
            access_token: Dhan JWT token
            client_id: Dhan client ID
        """
        self.access_token = access_token
        self.client_id = client_id
        # Build URL with query parameters (auth in URL, not headers)
        self.ws_url = f"wss://api-feed.dhan.co?version=2&token={access_token}&clientId={client_id}&authType=2"
        
        self.websocket = None
        self.is_connected = False
        self.subscriptions = {}
        
        # Callbacks
        self.on_tick_callback: Optional[Callable[[TickData], None]] = None
        self.on_depth_callback: Optional[Callable[[MarketDepth], None]] = None
        self.on_error_callback: Optional[Callable[[str], None]] = None
        
        logger.info("Dhan WebSocket client initialized")

    @staticmethod
    def _exchange_string(exchange_segment: ExchangeSegment) -> str:
        exchange_map = {
            0: "IDX_I",
            1: "NSE_EQ",
            2: "NSE_FNO",
            3: "NSE_CURRENCY",
            4: "BSE_EQ",
            5: "MCX_COMM",
            7: "BSE_CURRENCY",
            8: "BSE_FNO",
        }
        return exchange_map.get(exchange_segment.value, "IDX_I")
    
    async def connect(self):
        """Establish WebSocket connection with retry logic"""
        max_retries = 5
        retry_count = 0
        
        while retry_count < max_retries:
            try:
                logger.info(f"Connecting to Dhan WebSocket Feed (attempt {retry_count + 1}/{max_retries})...")
                
                connect_kwargs = {
                    "ping_interval": 30,
                    "ping_timeout": 10,
                }

                self.websocket = await websockets.connect(
                    self.ws_url,
                    **connect_kwargs
                )
                
                self.is_connected = True
                logger.success("WebSocket connected successfully ✓")
                
                # Start message receiver
                asyncio.create_task(self._receive_messages())
                return  # Success, exit retry loop
                
            except Exception as e:
                retry_count += 1
                logger.error(f"WebSocket connection failed (attempt {retry_count}/{max_retries}): {e}")
                self.is_connected = False
                
                if retry_count < max_retries:
                    wait_time = 2 ** retry_count  # Exponential backoff: 2, 4, 8, 16 seconds
                    logger.info(f"Retrying in {wait_time} seconds...")
                    await asyncio.sleep(wait_time)
                else:
                    logger.error("Failed to connect after maximum retries. Check your token validity.")
                    if self.on_error_callback:
                        self.on_error_callback(str(e))
    
    async def disconnect(self):
        """Close WebSocket connection"""
        if self.websocket:
            await self.websocket.close()
            self.is_connected = False
            logger.info("WebSocket disconnected")
    
    async def subscribe_ticker(
        self,
        security_id: str,
        exchange_segment: ExchangeSegment,
        instrument_type: InstrumentType
    ):
        """
        Subscribe to ticker (LTP, Volume, OI)
        
        Args:
            security_id: Security identifier (e.g., '13' for NIFTY)
            exchange_segment: Exchange segment
            instrument_type: Instrument type
        """
        if not self.is_connected:
            logger.error("WebSocket not connected")
            return
        
        subscription_code = 15  # Ticker data
        
        # Map exchange segment to string format expected by Dhan v2 API
        actual_exchange = self._exchange_string(exchange_segment)
        
        request = {
            "RequestCode": subscription_code,
            "InstrumentCount": 1,
            "InstrumentList": [{
                "ExchangeSegment": actual_exchange,
                "SecurityId": str(security_id)
            }]
        }
        
        try:
            await self.websocket.send(json.dumps(request))
            
            key = f"{exchange_segment.value}:{security_id}"
            self.subscriptions[key] = "ticker"
            
            logger.info(f"Subscribed to ticker: {security_id} ({exchange_segment.name})")
            
        except Exception as e:
            logger.error(f"Failed to subscribe: {e}")
    
    async def subscribe_quote(
        self,
        security_id: str,
        exchange_segment: ExchangeSegment,
        instrument_type: InstrumentType
    ):
        """
        Subscribe to quote (LTP + Best Bid/Ask + OHLC)
        
        Args:
            security_id: Security identifier
            exchange_segment: Exchange segment
            instrument_type: Instrument type
        """
        if not self.is_connected:
            logger.error("WebSocket not connected")
            return
        
        subscription_code = 17  # Quote data
        
        request = {
            "RequestCode": subscription_code,
            "InstrumentCount": 1,
            "InstrumentList": [{
                "ExchangeSegment": exchange_segment.value,
                "SecurityId": security_id,
                "InstrumentType": instrument_type.value
            }]
        }
        
        try:
            await self.websocket.send(json.dumps(request))
            
            key = f"{exchange_segment.value}:{security_id}"
            self.subscriptions[key] = "quote"
            
            logger.info(f"Subscribed to quote: {security_id} ({exchange_segment.name})")
            
        except Exception as e:
            logger.error(f"Failed to subscribe: {e}")
    
    async def subscribe_depth(
        self,
        security_id: str,
        exchange_segment: ExchangeSegment,
        instrument_type: InstrumentType
    ):
        """
        Subscribe to 20-level market depth
        
        Args:
            security_id: Security identifier
            exchange_segment: Exchange segment
            instrument_type: Instrument type
        """
        if not self.is_connected:
            logger.error("WebSocket not connected")
            return
        
        subscription_code = 19  # Market depth (v1-style; v2 prefers Full=21)
        actual_exchange = self._exchange_string(exchange_segment)
        
        request = {
            "RequestCode": subscription_code,
            "InstrumentCount": 1,
            "InstrumentList": [{
                "ExchangeSegment": actual_exchange,
                "SecurityId": str(security_id),
            }]
        }
        
        try:
            await self.websocket.send(json.dumps(request))
            
            key = f"{exchange_segment.value}:{security_id}"
            self.subscriptions[key] = "depth"
            
            logger.info(f"Subscribed to depth: {security_id} ({exchange_segment.name})")
            
        except Exception as e:
            logger.error(f"Failed to subscribe: {e}")

    async def subscribe_full(
        self,
        security_id: str,
        exchange_segment: ExchangeSegment,
        instrument_type: InstrumentType = InstrumentType.FUTIDX,
    ):
        """Subscribe to Full packet (v2): LTP + 5-level book in binary feed."""
        if not self.is_connected:
            logger.error("WebSocket not connected")
            return
        actual_exchange = self._exchange_string(exchange_segment)
        request = {
            "RequestCode": 21,
            "InstrumentCount": 1,
            "InstrumentList": [{
                "ExchangeSegment": actual_exchange,
                "SecurityId": str(security_id),
            }],
        }
        try:
            await self.websocket.send(json.dumps(request))
            key = f"{exchange_segment.value}:{security_id}"
            self.subscriptions[key] = "full"
            logger.info(f"Subscribed to full feed: {security_id} ({exchange_segment.name})")
        except Exception as e:
            logger.error(f"Failed to subscribe full: {e}")
    
    async def subscribe_batch_ticker(self, instruments: list) -> bool:
        """
        Subscribe to ticker (LTP) for multiple instruments at once.

        Args:
            instruments: List of dicts with keys 'exchange_segment' (str like "NSE_FNO")
                         and 'security_id' (str).

        Returns:
            True when the subscribe frame was sent, False otherwise. Callers use
            this to avoid marking contracts as subscribed after a failed send.
        """
        if not self.is_connected or not instruments:
            return False
        request = {
            "RequestCode": 15,
            "InstrumentCount": len(instruments),
            "InstrumentList": [
                {"ExchangeSegment": inst["exchange_segment"], "SecurityId": str(inst["security_id"])}
                for inst in instruments
            ],
        }
        try:
            await self.websocket.send(json.dumps(request))
            for inst in instruments:
                key = f"{inst['exchange_segment']}:{inst['security_id']}"
                self.subscriptions[key] = "ticker"
            logger.info(f"Batch subscribed to {len(instruments)} option instruments")
            return True
        except Exception as e:
            logger.error(f"Batch subscribe failed: {e}")
            return False

    async def unsubscribe_batch_ticker(self, instruments: list):
        """Unsubscribe from ticker for multiple instruments at once."""
        if not self.is_connected or not instruments:
            return
        request = {
            "RequestCode": 16,
            "InstrumentCount": len(instruments),
            "InstrumentList": [
                {"ExchangeSegment": inst["exchange_segment"], "SecurityId": str(inst["security_id"])}
                for inst in instruments
            ],
        }
        try:
            await self.websocket.send(json.dumps(request))
            for inst in instruments:
                key = f"{inst['exchange_segment']}:{inst['security_id']}"
                self.subscriptions.pop(key, None)
            logger.info(f"Batch unsubscribed from {len(instruments)} instruments")
        except Exception as e:
            logger.error(f"Batch unsubscribe failed: {e}")

    async def unsubscribe(
        self,
        security_id: str,
        exchange_segment: ExchangeSegment,
        instrument_type: InstrumentType,
        subscription_type: str = "ticker"
    ):
        """
        Unsubscribe from instrument
        
        Args:
            security_id: Security identifier
            exchange_segment: Exchange segment
            instrument_type: Instrument type
            subscription_type: 'ticker', 'quote', or 'depth'
        """
        if not self.is_connected:
            return
        
        code_map = {
            "ticker": 16,
            "quote": 18,
            "depth": 20
        }
        
        subscription_code = code_map.get(subscription_type, 16)
        
        request = {
            "RequestCode": subscription_code,
            "InstrumentCount": 1,
            "InstrumentList": [{
                "ExchangeSegment": exchange_segment.value,
                "SecurityId": security_id,
                "InstrumentType": instrument_type.value
            }]
        }
        
        try:
            await self.websocket.send(json.dumps(request))
            
            key = f"{exchange_segment.value}:{security_id}"
            if key in self.subscriptions:
                del self.subscriptions[key]
            
            logger.info(f"Unsubscribed from {subscription_type}: {security_id}")
            
        except Exception as e:
            logger.error(f"Failed to unsubscribe: {e}")
    
    async def _receive_messages(self):
        """Receive and process WebSocket messages"""
        try:
            async for message in self.websocket:
                try:
                    # Check if binary data
                    if isinstance(message, bytes):
                        await self._process_binary_message(message)
                    else:
                        # JSON message
                        data = json.loads(message)
                        await self._process_message(data)
                except json.JSONDecodeError:
                    await self._process_binary_message(message.encode() if isinstance(message, str) else message)
                except Exception as e:
                    logger.error(f"Error processing message: {e}")
        
        except websockets.exceptions.ConnectionClosed as e:
            logger.warning(f"WebSocket connection closed: {e.rcvd_then_sent}")
            self.is_connected = False
            logger.error(f"Close code: {e.rcvd.code if e.rcvd else 'None'}, reason: {e.rcvd.reason if e.rcvd else 'No reason'}")
            logger.info("This usually means: invalid token, expired token, or authentication failed")
        except Exception as e:
            logger.error(f"Error in message receiver: {e}")
            self.is_connected = False
            if self.on_error_callback:
                self.on_error_callback(str(e))
    
    async def _process_message(self, data: Dict):
        """Process JSON message from WebSocket"""
        try:
            # Ticker/Quote data
            if 'type' in data and data['type'] == 'Ticker':
                tick = self._parse_tick_data(data)
                if self.on_tick_callback:
                    self.on_tick_callback(tick)
            
            elif 'type' in data and data['type'] == 'Quote':
                tick = self._parse_quote_data(data)
                if self.on_tick_callback:
                    self.on_tick_callback(tick)
            
            # Market depth data
            elif 'type' in data and data['type'] == 'MarketDepth':
                depth = self._parse_depth_data(data)
                if self.on_depth_callback:
                    self.on_depth_callback(depth)
            
            else:
                logger.debug(f"Unknown message type: {data}")
        
        except Exception as e:
            logger.error(f"Error parsing message: {e}")
    
    def _depth_from_rows(self, sec_id: str, exchange_segment: int, depth_rows: List[Dict]) -> MarketDepth:
        bids = []
        asks = []
        for row in depth_rows or []:
            bpx = float(row.get("bid_price") or row.get("price_bid") or 0)
            bqty = int(row.get("bid_quantity") or row.get("qty") or 0)
            bord = int(row.get("bid_orders") or row.get("orders") or 0)
            apx = float(row.get("ask_price") or row.get("price_ask") or 0)
            aqty = int(row.get("ask_quantity") or 0)
            aord = int(row.get("ask_orders") or 0)
            if bpx > 0 and bqty > 0:
                bids.append({"price": bpx, "qty": bqty, "orders": bord})
            if apx > 0 and aqty > 0:
                asks.append({"price": apx, "qty": aqty, "orders": aord})
        bids.sort(key=lambda r: -r["price"])
        asks.sort(key=lambda r: r["price"])
        return MarketDepth(
            security_id=str(sec_id),
            exchange_segment=exchange_segment,
            bids=bids,
            asks=asks,
            timestamp=datetime.now(),
        )

    def _parse_depth_packet(self, data: bytes) -> Optional[MarketDepth]:
        """Parse 5-level depth from binary msg types 3 (depth) or 8 (full)."""
        import struct

        if len(data) < 112:
            return None
        header = struct.unpack("<BHBIf", data[0:12])
        exchange_segment = header[2]
        sec_id = str(header[3])
        depth_binary = data[12:112]
        packet_format = "<IIHHff"
        packet_size = struct.calcsize(packet_format)
        rows = []
        for i in range(5):
            start = i * packet_size
            end = start + packet_size
            if end > len(depth_binary):
                break
            pkt = struct.unpack(packet_format, depth_binary[start:end])
            rows.append({
                "bid_quantity": pkt[0],
                "ask_quantity": pkt[1],
                "bid_orders": pkt[2],
                "ask_orders": pkt[3],
                "bid_price": pkt[4],
                "ask_price": pkt[5],
            })
        return self._depth_from_rows(sec_id, exchange_segment, rows)

    def _parse_full_packet(self, data: bytes) -> Optional[MarketDepth]:
        import struct

        if len(data) < 162:
            return None
        unpacked = struct.unpack("<BHBIfHIfIIIIIIffff100s", data[0:162])
        exchange_segment = unpacked[2]
        sec_id = str(unpacked[3])
        ltp = float(unpacked[4])
        depth_binary = unpacked[18]
        packet_format = "<IIHHff"
        packet_size = struct.calcsize(packet_format)
        rows = []
        for i in range(5):
            start = i * packet_size
            end = start + packet_size
            if end > len(depth_binary):
                break
            pkt = struct.unpack(packet_format, depth_binary[start:end])
            rows.append({
                "bid_quantity": pkt[0],
                "ask_quantity": pkt[1],
                "bid_orders": pkt[2],
                "ask_orders": pkt[3],
                "bid_price": pkt[4],
                "ask_price": pkt[5],
            })
        depth = self._depth_from_rows(sec_id, exchange_segment, rows)
        if self.on_tick_callback and ltp > 0:
            tick = TickData(
                security_id=sec_id,
                exchange_segment=exchange_segment,
                ltp=ltp,
                ltt=None,
                ltq=int(unpacked[5] or 0) or None,
                volume=int(unpacked[8] or 0) or None,
                bid=rows[0]["bid_price"] if rows else None,
                ask=rows[0]["ask_price"] if rows else None,
                oi=int(unpacked[11] or 0) or None,
                oi_change=None,
                timestamp=datetime.now(),
            )
            self.on_tick_callback(tick)
        return depth

    async def _process_binary_message(self, data: bytes):
        """Process binary message from Dhan WebSocket (v2 ticker format)"""
        if len(data) < 1:
            return
            
        try:
            import struct
            
            # First byte indicates message type
            msg_type = data[0]
            
            if msg_type == 2:  # Ticker data
                # Format: <BHBIfI = type(1), ?(2), exchange_seg(1), security_id(4), ltp(4), ?(4) = 16 bytes
                if len(data) < 16:
                    return
                unpacked = struct.unpack('<BHBIfI', data[0:16])
                exchange_segment = unpacked[2]
                security_id = unpacked[3]
                ltp = unpacked[4]
                
                tick = TickData(
                    security_id=str(security_id),
                    exchange_segment=exchange_segment,
                    ltp=ltp,
                    ltt=None,
                    ltq=None,
                    volume=None,
                    bid=None,
                    ask=None,
                    oi=None,
                    oi_change=None,
                    timestamp=datetime.now()
                )
                
                if self.on_tick_callback:
                    self.on_tick_callback(tick)

            elif msg_type == 3:  # 5-level market depth packet
                depth = self._parse_depth_packet(data)
                if depth and self.on_depth_callback:
                    self.on_depth_callback(depth)

            elif msg_type == 8:  # Full packet (LTP + 5-level depth)
                depth = self._parse_full_packet(data)
                if depth and self.on_depth_callback:
                    self.on_depth_callback(depth)
            
            elif msg_type == 4:  # Quote data
                pass
            
            elif msg_type == 50:  # Server disconnection
                logger.warning("Server disconnection message received")
                
        except Exception as e:
            logger.debug(f"Binary message parse error: {e}")
    
    def _parse_tick_data(self, data: Dict) -> TickData:
        """Parse ticker data"""
        return TickData(
            security_id=data.get('security_id', ''),
            exchange_segment=data.get('exchange_segment', 0),
            ltp=float(data.get('LTP', 0.0)),
            ltt=datetime.fromtimestamp(data.get('LTT', 0)) if 'LTT' in data else None,
            ltq=data.get('LTQ'),
            volume=data.get('volume'),
            bid=data.get('bestBidPrice'),
            ask=data.get('bestAskPrice'),
            oi=data.get('openInterest'),
            oi_change=data.get('OIChange'),
            timestamp=datetime.now()
        )
    
    def _parse_quote_data(self, data: Dict) -> TickData:
        """Parse quote data"""
        return TickData(
            security_id=data.get('security_id', ''),
            exchange_segment=data.get('exchange_segment', 0),
            ltp=float(data.get('LTP', 0.0)),
            ltt=datetime.fromtimestamp(data.get('LTT', 0)) if 'LTT' in data else None,
            ltq=data.get('LTQ'),
            volume=data.get('volume'),
            bid=float(data.get('bestBidPrice', 0.0)),
            ask=float(data.get('bestAskPrice', 0.0)),
            oi=data.get('openInterest'),
            oi_change=data.get('OIChange'),
            timestamp=datetime.now()
        )
    
    def _parse_depth_data(self, data: Dict) -> MarketDepth:
        """Parse market depth data"""
        bids = []
        asks = []
        
        # Parse bid levels
        if 'bids' in data:
            for bid in data['bids']:
                bids.append({
                    'price': float(bid.get('price', 0.0)),
                    'qty': int(bid.get('quantity', 0)),
                    'orders': int(bid.get('orders', 0))
                })
        
        # Parse ask levels
        if 'asks' in data:
            for ask in data['asks']:
                asks.append({
                    'price': float(ask.get('price', 0.0)),
                    'qty': int(ask.get('quantity', 0)),
                    'orders': int(ask.get('orders', 0))
                })
        
        return MarketDepth(
            security_id=data.get('security_id', ''),
            exchange_segment=data.get('exchange_segment', 0),
            bids=bids,
            asks=asks,
            timestamp=datetime.now()
        )
    
    def on_tick(self, callback: Callable[[TickData], None]):
        """Register callback for tick data"""
        self.on_tick_callback = callback
    
    def on_depth(self, callback: Callable[[MarketDepth], None]):
        """Register callback for market depth"""
        self.on_depth_callback = callback
    
    def on_error(self, callback: Callable[[str], None]):
        """Register callback for errors"""
        self.on_error_callback = callback


# Example usage
async def example_usage():
    """Example: Subscribe to NIFTY real-time feed"""
    
    # Initialize
    ws = DhanWebSocket(
        access_token="YOUR_ACCESS_TOKEN",
        client_id="YOUR_CLIENT_ID"
    )
    
    # Define callbacks
    def on_tick(tick: TickData):
        logger.info(f"NIFTY LTP: ₹{tick.ltp:.2f} | Volume: {tick.volume} | OI: {tick.oi}")
    
    def on_depth(depth: MarketDepth):
        best_bid = depth.bids[0] if depth.bids else None
        best_ask = depth.asks[0] if depth.asks else None
        logger.info(f"Best Bid: {best_bid} | Best Ask: {best_ask}")
    
    def on_error(error: str):
        logger.error(f"WebSocket error: {error}")
    
    # Register callbacks
    ws.on_tick(on_tick)
    ws.on_depth(on_depth)
    ws.on_error(on_error)
    
    # Connect
    await ws.connect()
    
    # Subscribe to NIFTY ticker
    await ws.subscribe_ticker(
        security_id='13',  # NIFTY
        exchange_segment=ExchangeSegment.IDX_I,
        instrument_type=InstrumentType.INDEX
    )
    
    # Subscribe to NIFTY option (example: 25300 CE)
    await ws.subscribe_quote(
        security_id='STRIKE_SECURITY_ID',  # Get from option chain API
        exchange_segment=ExchangeSegment.NSE_FNO,
        instrument_type=InstrumentType.OPTIDX
    )
    
    # Keep connection alive
    try:
        while True:
            await asyncio.sleep(1)
    except KeyboardInterrupt:
        logger.info("Stopping...")
        await ws.disconnect()


if __name__ == "__main__":
    asyncio.run(example_usage())
