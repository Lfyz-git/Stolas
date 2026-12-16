package main

import (
 "context"
 "encoding/json"
 "io"
 "fmt"
 "sync/atomic"
 "net/http"
 "net/http/httptest"
 "testing"
 "time"
)

func TestDiscoverySelection(t *testing.T) {
 var d discoveryResponse
 raw:=`{"download":{"probes":[{"url":"http://a.cdn.yandex.net/100gb"},{"url":"https://example.invalid/200gb"},{"url":"https://a.cdn.yandex.net/100kb"},{"url":"https://a.cdn.yandex.net/50mb"}]},"upload":{"probes":[{"size":30720,"postUrl":"https://a.cdn.yandex.net/x/upload-http?type=upload&sid=a&mid=m","statsUrl":"https://a.cdn.yandex.net/x/upload-http?type=stats&sid=a&mid=m"},{"size":10240,"postUrl":"https://b.cdn.yandex.net/x/upload-http?type=upload&sid=b&mid=m","statsUrl":"https://b.cdn.yandex.net/x/upload-http?type=stats&sid=b&mid=m"},{"postUrl":"https://b.cdn.yandex.net/x/upload-http?type=upload&sid=c&mid=m","statsUrl":"https://b.cdn.yandex.net/x/upload-http?type=stats&sid=d&mid=m"}]}}`
 if err:=json.Unmarshal([]byte(raw),&d);err!=nil {t.Fatal(err)}
 target,err:=selectYandexDownload(d)
 if err!=nil || target!="https://a.cdn.yandex.net/50mb" {t.Fatalf("download: %s %v",target,err)}
 pairs:=selectYandexUploads(d,4)
 if len(pairs)!=2 || pairs[0].host!="a.cdn.yandex.net" || pairs[1].host!="b.cdn.yandex.net" {t.Fatalf("upload: %+v",pairs)}
 if _,err:=selectYandexDownload(discoveryResponse{});err==nil {t.Fatal("empty discovery accepted")}
}

func TestHTTPMeasurement(t *testing.T) {
 s:=httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter,r *http.Request){
  if r.Method==http.MethodPost {
   n,err:=io.Copy(io.Discard,r.Body)
   if err!=nil || n!=65536 {http.Error(w,"bad body",400);return}
   w.WriteHeader(204)
   return
  }
  _,_=w.Write(make([]byte,65536))
 }))
 defer s.Close()
 c:=newHTTPClient(2)
 defer c.CloseIdleConnections()
 for _,dir:=range []string{"download","upload"} {
  r:=measureHTTP(context.Background(),c,"test",s.URL,dir,65536,2,500*time.Millisecond)
  if r.Status!="ok" || r.Bytes<=0 || r.Mbps<=0 || len(r.Streams)!=2 {t.Fatalf("%+v",r)}
  for _,stream:=range r.Streams {
   if len(stream.RemoteIPs)!=1 || stream.RemoteIPs[0]!="127.0.0.1" {t.Fatalf("remote IP: %+v",stream)}
  }
 }
}

func TestHTTPFailure(t *testing.T) {
 s:=httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter,r *http.Request){http.Error(w,"busy",503)}))
 defer s.Close()
 c:=newHTTPClient(1)
 defer c.CloseIdleConnections()
 r:=measureHTTP(context.Background(),c,"test",s.URL,"download",0,1,time.Second)
 if r.Status!="measurement_failed" || r.Bytes!=0 {t.Fatalf("%+v",r)}
}

func TestServerConfirmedUpload(t *testing.T) {
 var bytes atomic.Int64
 s:=httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter,r *http.Request){
  if r.Method==http.MethodPost {
   n,err:=io.Copy(io.Discard,r.Body)
   bytes.Add(n)
   if err!=nil {return}
   w.WriteHeader(200)
   _,_=w.Write([]byte("OK"))
   return
  }
  w.Header().Set("Content-Type","text/event-stream")
  // Real CDN sessions start with a zero-byte frame and i=0.
  _,_=fmt.Fprintf(w,"data: {\"k\":\"u\",\"b\":0,\"i\":0,\"t\":%d}\n\n",time.Now().UnixMilli())
  w.(http.Flusher).Flush()
  ticker:=time.NewTicker(50*time.Millisecond)
  defer ticker.Stop()
  for {
   select {
   case now:=<-ticker.C:
    _,_=fmt.Fprintf(w,"data: {\"k\":\"u\",\"b\":%d,\"i\":50,\"t\":%d}\n\n",bytes.Swap(0),now.UnixMilli())
    w.(http.Flusher).Flush()
   case <-r.Context().Done():return
   }
  }
 }))
 defer s.Close()
 r:=measureYandexUpload(context.Background(),[]uploadPair{{post:s.URL+"/post",stats:s.URL+"/stats",host:"local"}},2*time.Second)
 if r.Status!="ok" || r.Bytes<=0 || r.Streams[0].StatsEvents<10 || r.Accounting!="server_received_bytes" {t.Fatalf("%+v streams=%+v",r,r.Streams)}
}

func TestCounterCoverage(t *testing.T) {
 start:=time.Now()
 w:=uploadWindow{start:start,end:start.Add(15*time.Second)}
 c:=uploadCounter{bytes:1000,ticks:100,first:start,last:w.end.Add(-50*time.Millisecond),firstServer:1000,lastServer:2000}
 if checkUploadCounter(c,&w)==nil {t.Fatal("frozen server clock accepted")}
 c.lastServer=15900
 if err:=checkUploadCounter(c,&w);err!=nil {t.Fatal(err)}
 c.bytes=0
 if checkUploadCounter(c,&w)==nil {t.Fatal("no server bytes accepted")}
}
