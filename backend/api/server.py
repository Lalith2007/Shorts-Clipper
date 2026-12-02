"""Owned-worker quiescence precedes Uvicorn's bounded HTTP response drain."""
import argparse
import uvicorn

class GracefulServer(uvicorn.Server):
    async def shutdown(self,sockets=None):
        quiesce=getattr(getattr(self.config.app,'state',None),'quiesce',None)
        if quiesce is not None:await quiesce()
        await super().shutdown(sockets)

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--host',default='127.0.0.1');parser.add_argument('--port',type=int,default=8000)
    args=parser.parse_args()
    from backend.api.app import app
    GracefulServer(uvicorn.Config(app,host=args.host,port=args.port,proxy_headers=False,timeout_graceful_shutdown=15)).run()
