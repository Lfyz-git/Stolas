package main

import (
 "context"
 "encoding/json"
 "io"
 "net/http"
 "net/http/httptest"
 "testing"
 "time"
)

func TestDiscoverySelection(t *testing.T) {
 var d discoveryResponse
 err:=json.Unmarshal([]byte(`{"download":{"probes":[{"url":"http://bad/100gb"},{"url":"https://example.test/100kb"},{"url":"https://example.test/50mb"}]},"upload":{"probes":[{"url":"https://example.test/upload","size":1048576}]}}`),&d)
 if err!=nil {t.Fatal(err)}
 target,_,err:=selectYandex(d,"download")
 if err!=nil || target!="https://example.test/50mb" {t.Fatalf("download: %s %v",target,err)}
 target,size,err:=selectYandex(d,"upload")
 if err!=nil || target!="https://example.test/upload" || size!=1048576 {t.Fatalf("upload: %s %d %v",target,size,err)}
 if _,_,err:=selectYandex(discoveryResponse{},"download");err==nil {t.Fatal("empty discovery accepted")}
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
