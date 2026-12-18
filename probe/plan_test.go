package main

import (
 "context"
 "io"
 "net"
 "net/http"
 "net/http/httptest"
 "testing"
 "time"
)

func TestPinnedClientOnlyUsesApprovedAddress(t *testing.T) {
 s:=httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter,r *http.Request){
  _,_=w.Write([]byte("approved"))
 }))
 defer s.Close()
 _,port,err:=net.SplitHostPort(s.Listener.Addr().String())
 if err!=nil {t.Fatal(err)}
 client:=pinnedHTTPClient(1,map[string]string{"probe.example.test":"127.0.0.1"},"",time.Second)
 defer client.CloseIdleConnections()
 response,err:=client.Get("http://probe.example.test:"+port)
 if err!=nil {t.Fatal(err)}
 data,err:=io.ReadAll(response.Body)
 response.Body.Close()
 if err!=nil || string(data)!="approved" {t.Fatalf("response: %s %v",data,err)}
 if _,err=client.Get("http://other.example.test:"+port);err==nil {t.Fatal("unapproved address accepted")}
}

func TestValidateMeasurementPlan(t *testing.T) {
 p:=measurementPlan{Provider:"yandex",Direction:"upload",Uploads:[]planPair{{
  Post:"https://a.cdn.yandex.net/x/upload-http?type=upload&sid=a&mid=m",
  Stats:"https://a.cdn.yandex.net/x/upload-http?type=stats&sid=a&mid=m",
 }},Addresses:map[string]string{"a.cdn.yandex.net":"192.0.2.1"}}
 if _,err:=p.validate(4);err!=nil {t.Fatal(err)}
 p.Addresses["b.cdn.yandex.net"]="192.0.2.2"
 if _,err:=p.validate(4);err==nil {t.Fatal("unexpected address accepted")}
 delete(p.Addresses,"b.cdn.yandex.net")
 p.Addresses["a.cdn.yandex.net"]="::1"
 if _,err:=p.validate(4);err==nil {t.Fatal("IPv6 accepted")}
}

func TestPrepareIperfWithoutTransfer(t *testing.T) {
 p,err:=preparePlan(context.Background(),"iperf3","download","","127.0.0.1",5201,4,"",time.Second)
 if err!=nil || p.Addresses["127.0.0.1"]!="127.0.0.1" || p.Port!=5201 {t.Fatalf("plan: %+v %v",p,err)}
}
