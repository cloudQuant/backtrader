"""Run unmodified pytest plugin autoload while forbidding any TCP/UDP connect."""
import socket,sys
class OfflineSocket(socket.socket):
    def connect(self,*args,**kwargs):raise OSError('network disabled for offline collection')
    def connect_ex(self,*args,**kwargs):return 101
socket.socket=OfflineSocket
def offline(*args,**kwargs):raise OSError('network disabled for offline collection')
socket.create_connection=offline
import pytest
raise SystemExit(pytest.main(sys.argv[1:]))
